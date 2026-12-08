#!/usr/bin/env python3
"""Синтез саундтрека «ЭРА ЧЕЛОВЕКА» под таймлайн манифеста.

Ничего не скачиваем и не берём чужого: всё синтезируется numpy по секундам
из remotion/public/timing-manifest.json. Получается кинематографичный гибрид:
дрон 36 Гц -> пиано-остинато -> струнные -> тайко/бас -> хор (форманты) -> аккорд.

Акценты ставятся автоматически на:
  * начало каждого акта (низкий удар + обратный свелл),
  * четыре глагола «Не бойся / Учись / Создавай / Веди» (тайко),
  * «Я умножу тебя» (хоровой свелл),
  * после «Веди» — 2 секунды полной тишины, как в сценарии.

Дакинг: громкость музыки опускается под голос до −7 дБ по огибающей
дорожки голоса (attack 70 мс, release 450 мс).

usage:
  python tools/synth_score_manifest.py
  python tools/synth_score_manifest.py --out assets/audio/score-manifest.wav
"""
import argparse, array, json, math, subprocess, sys, wave
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parent.parent
SR = 48000
TIMING = ROOT / "remotion" / "public" / "timing-manifest.json"
VOICE = ROOT / "remotion" / "public" / "audio" / "voice_track-manifest.mp3"
OUT = ROOT / "assets" / "audio" / "score-manifest.wav"
rng = np.random.default_rng(7)


# ---------------------------------------------------------------- утилиты
def sec(x):
    return int(round(x * SR))


def noise(n):
    return rng.standard_normal(n).astype(np.float32)


def onepole_lp(x, cutoff):
    """Однополюсный ФНЧ через FFT (мягкий спад, без фазовых артефактов)."""
    if cutoff >= SR / 2:
        return x
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    H = 1.0 / np.sqrt(1.0 + (f / cutoff) ** 2)
    return np.fft.irfft(X * H, len(x)).astype(np.float32)


def bandpass(x, center, width):
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(len(x), 1 / SR)
    H = np.exp(-0.5 * ((f - center) / width) ** 2)
    return np.fft.irfft(X * H, len(x)).astype(np.float32)


def env_adsr(n, a=0.05, d=0.2, s=0.7, r=0.4):
    an, dn, rn = sec(a), sec(d), sec(r)
    sn = max(0, n - an - dn - rn)
    e = np.concatenate([
        np.linspace(0, 1, max(1, an), dtype=np.float32),
        np.linspace(1, s, max(1, dn), dtype=np.float32),
        np.full(sn, s, dtype=np.float32),
        np.linspace(s, 0, max(1, rn), dtype=np.float32),
    ])
    if len(e) < n:
        e = np.pad(e, (0, n - len(e)))
    return e[:n]


def place(buf, t0, x, gain=1.0, pan=0.0):
    """Микширует монодорожку x в стерео-буфер buf (N,2) со времени t0 и панорамой."""
    place_st(buf, t0, x, gain, pan)


def place_st(buf, t0, x, gain=1.0, pan=0.0):
    """Стерео-дорожка с панорамой (−1..1)."""
    gl = gain * math.sqrt(max(0.0, 0.5 * (1 - pan)))
    gr = gain * math.sqrt(max(0.0, 0.5 * (1 + pan)))
    i = sec(t0)
    if i >= len(buf):
        return
    j = min(len(buf), i + len(x))
    buf[i:j, 0] += x[: j - i] * gl
    buf[i:j, 1] += x[: j - i] * gr


# ---------------------------------------------------------------- инструменты
def saw_stack(freq, n, detune=0.006, voices=5):
    """Пила из нескольких расстроенных голосов — основа струнных и брасса."""
    t = np.arange(n, dtype=np.float32) / SR
    out = np.zeros(n, dtype=np.float32)
    for v in range(voices):
        d = 1.0 + detune * (v - (voices - 1) / 2)
        ph = (freq * d * t) % 1.0
        out += (2.0 * ph - 1.0)
    return out / voices


def sine(freq, n, phase=0.0):
    t = np.arange(n, dtype=np.float32) / SR
    return np.sin(2 * np.pi * freq * t + phase).astype(np.float32)


def piano(freq, dur, vel=1.0):
    """Мягкое пианино: аддитивно 1,2,3,4,5-я гармоники с разными затуханиями."""
    n = sec(dur)
    t = np.arange(n, dtype=np.float32) / SR
    out = np.zeros(n, dtype=np.float32)
    for k, a in [(1, 1.0), (2, 0.42), (3, 0.22), (4, 0.11), (5, 0.06)]:
        out += a * np.sin(2 * np.pi * freq * k * t + rng.uniform(0, 6.28))
    decay = np.exp(-t * (1.6 + freq / 220))
    out *= decay
    # стук молоточка
    click = np.exp(-t * 60) * bandpass(noise(n), 2200, 900) * 0.25
    out = out + click
    attack = np.minimum(1.0, t / 0.006)
    return (out * attack * vel).astype(np.float32) * 0.5


def strings(freq, dur, amp=1.0, a=0.9, r=1.2):
    n = sec(dur)
    x = saw_stack(freq, n, detune=0.008, voices=6)
    x = onepole_lp(x, 1600 + freq * 2)
    # вибрато
    t = np.arange(n, dtype=np.float32) / SR
    vib = 1.0 + 0.0035 * np.sin(2 * np.pi * 4.8 * t + rng.uniform(0, 6.28))
    x = x * vib
    return (x * env_adsr(n, a, 0.3, 0.85, r) * amp).astype(np.float32)


def pad(freqs, dur, amp=1.0, a=1.5, cutoff=2200):
    n = sec(dur)
    x = np.zeros(n, dtype=np.float32)
    for f in freqs:
        x += saw_stack(f, n, detune=0.006, voices=4)
    x = onepole_lp(x, cutoff)
    return (x * env_adsr(n, a, 0.6, 0.9, 2.0) * amp / max(1, len(freqs))).astype(np.float32)


def brass(freq, dur, amp=1.0, a=0.12):
    n = sec(dur)
    x = saw_stack(freq, n, detune=0.01, voices=5)
    t = np.arange(n, dtype=np.float32) / SR
    # «медный» фильтр: открывается на атаке
    bright = onepole_lp(x, 3200)
    dark = onepole_lp(x, 900)
    k = np.clip(t / 0.35, 0, 1)[:, None] if False else np.clip(t / 0.35, 0, 1).astype(np.float32)
    x = dark * (1 - k) + bright * k
    return (x * env_adsr(n, a, 0.15, 0.8, 0.5) * amp).astype(np.float32)


def choir(freqs, dur, amp=1.0, a=1.2, r=2.0):
    """Хор-приближение: пилы + форманты гласной «а»."""
    n = sec(dur)
    x = np.zeros(n, dtype=np.float32)
    for f in freqs:
        for v in range(3):
            x += saw_stack(f * (1 + 0.004 * (v - 1)), n, detune=0.004, voices=3)
    t = np.arange(n, dtype=np.float32) / SR
    x = np.fft.irfft(np.fft.rfft(x) * sum(
        [np.exp(-0.5 * ((np.fft.rfftfreq(n, 1 / SR) - f0) / bw) ** 2) * g
         for f0, bw, g in [(700, 90, 1.0), (1150, 130, 0.55), (2600, 220, 0.25)]]), n).astype(np.float32)
    # «дыхание» хора
    x *= (1.0 + 0.06 * np.sin(2 * np.pi * 0.7 * t))
    return (x * env_adsr(n, a, 0.5, 0.9, r) * amp / max(1, len(freqs))).astype(np.float32)


def taiko(amp=1.0):
    n = sec(2.4)
    t = np.arange(n, dtype=np.float32) / SR
    f = 92 * np.exp(-t * 1.4) + 48
    body = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 3.2)
    skin = bandpass(noise(n), 900, 700) * np.exp(-t * 16) * 0.5
    room = onepole_lp(noise(n), 400) * np.exp(-t * 6) * 0.12
    return ((body + skin + room) * amp).astype(np.float32)


def impact(amp=1.0, dur=2.6):
    n = sec(dur)
    t = np.arange(n, dtype=np.float32) / SR
    f = 68 * np.exp(-t * 0.9) + 31
    sub = np.sin(2 * np.pi * np.cumsum(f) / SR) * np.exp(-t * 2.1)
    burst = onepole_lp(noise(n), 1200) * np.exp(-t * 9) * 0.35
    return ((sub + burst) * amp).astype(np.float32)


def riser(dur=2.0, amp=1.0):
    n = sec(dur)
    x = noise(n)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / SR)
    # энергия растёт по частоте со временем — делаем через 4 слоя
    out = np.zeros(n, dtype=np.float32)
    for k, (c, w, g) in enumerate([(300, 220, 0.7), (900, 500, 0.5), (2400, 900, 0.3), (5200, 1600, 0.18)]):
        band = np.fft.irfft(X * np.exp(-0.5 * ((f - c) / w) ** 2), n).astype(np.float32)
        out += band * g
    k = np.linspace(0, 1, n, dtype=np.float32) ** 2
    return (out * k * amp).astype(np.float32)


def heartbeat(t0, bpm=62, amp=1.0, dur=1.2):
    n = sec(dur)
    t = np.arange(n, dtype=np.float32) / SR
    lub = np.sin(2 * np.pi * 46 * t) * np.exp(-t * 14)
    dub = np.sin(2 * np.pi * 40 * (t - 0.22)) * np.exp(-np.maximum(0, t - 0.22) * 16) * (t > 0.22)
    return ((lub + 0.7 * dub) * amp).astype(np.float32)


def whoosh(dur=0.9, amp=1.0):
    n = sec(dur)
    x = noise(n)
    X = np.fft.rfft(x)
    f = np.fft.rfftfreq(n, 1 / SR)
    bands = [(120, 90, 0.6), (400, 250, 0.4), (1200, 700, 0.25)]
    out = np.zeros(n, dtype=np.float32)
    for c, w, g in bands:
        out += np.fft.irfft(X * np.exp(-0.5 * ((f - c) / w) ** 2), n).astype(np.float32) * g
    k = np.sin(np.linspace(0, math.pi, n, dtype=np.float32)) ** 2
    return (out * k * amp).astype(np.float32)


# ---------------------------------------------------------------- реверб
def reverb(buf, wet=0.28, decay=2.2, predelay=0.03):
    """Дешёвый, но музыкальный реверб: 4 comb + 2 allpass (Schroeder) на канал."""
    def comb(x, delay_ms, g):
        d = sec(delay_ms / 1000)
        y = x.copy()
        for i in range(d, len(x)):
            y[i] += g * y[i - d]
        return y

    def allpass(x, delay_ms, g):
        d = sec(delay_ms / 1000)
        y = np.zeros_like(x)
        for i in range(len(x)):
            xd = x[i - d] if i >= d else 0.0
            yd = y[i - d] if i >= d else 0.0
            y[i] = -g * x[i] + xd + g * yd
        return y

    out = np.zeros_like(buf)
    for ch, off in [(0, 0.0), (1, 7.0)]:
        x = buf[:, ch]
        n = len(x)
        # предэхо-задержка
        pd = sec(predelay)
        x = np.concatenate([np.zeros(pd, dtype=np.float32), x])
        acc = np.zeros_like(x)
        for k, (d_ms, g) in enumerate([(29.7, 0.78), (37.1, 0.76), (41.1, 0.74), (43.7, 0.72)]):
            gg = g * (0.92 ** (decay / 2.2))
            acc += comb(x, d_ms + off, gg)
        acc /= 4
        acc = allpass(acc, 5.0 + off, 0.7)
        acc = allpass(acc, 1.7 + off, 0.7)
        acc = acc[pd:][:n] * wet
        out[:, ch] = acc
    return out


def duck(music, voice_path):
    """Огибающая голоса -> усиление музыки. Максимум −7 дБ."""
    ff = _ffmpeg()
    raw = subprocess.run([ff, "-v", "error", "-i", str(voice_path), "-ac", "1",
                          "-ar", str(SR), "-f", "f32le", "-"], capture_output=True).stdout
    v = np.frombuffer(raw, dtype=np.float32)
    hop = sec(0.05)
    frames = len(v) // hop
    env = np.array([np.sqrt(np.mean(v[i * hop:(i + 1) * hop] ** 2) + 1e-9)
                    for i in range(frames)], dtype=np.float32)
    env = env / (np.percentile(env, 95) + 1e-9)
    gain = np.clip(env, 0, 1) ** 0.6
    # сглаживание attack/release
    sm = np.zeros_like(gain)
    aA, aR = 0.18, 0.035
    for i, g in enumerate(gain):
        prev = sm[i - 1] if i else 0
        sm[i] = prev + (g - prev) * (aA if g > prev else aR)
    curve = 1.0 - 0.55 * np.clip(sm, 0, 1)     # −7 дБ в пике
    curve = np.repeat(curve, hop)[: len(music)]
    if len(curve) < len(music):
        curve = np.pad(curve, (0, len(music) - len(curve)), constant_values=1.0)
    return music * curve[:, None]


def _write_wav(path, x):
    """x — float32 стерео в «попугаях» ±32767."""
    with wave.open(str(path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(np.clip(x, -32768, 32767).astype(np.int16).tobytes())


def measure_lufs(path):
    """Интегральная громкость по EBU R128 (loudnorm измеряет бесшовно по всему файлу)."""
    ff = _ffmpeg()
    r = subprocess.run([ff, "-hide_banner", "-i", str(path), "-af",
                        "loudnorm=I=-16:TP=-1.5:LRA=11:print_format=json",
                        "-f", "null", "-"], capture_output=True, text=True)
    txt = r.stderr
    try:
        payload = txt[txt.rindex("{"):txt.rindex("}") + 1]
        return float(json.loads(payload)["input_i"])
    except Exception:
        return -16.0


def _ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


# ---------------------------------------------------------------- громкость
def rms_db(x):
    return 20.0 * math.log10(max(1e-9, float(np.sqrt(np.mean(x ** 2)))))


def ride_gain(x, target_db, lo=0.0, hi=None):
    """Плавно (за 0.6 с) подгоняет RMS отрезка к целевому, не больше hi раз."""
    cur = rms_db(x)
    if cur < -55:
        return x
    g = 10 ** ((target_db - cur) / 20.0)
    if hi is not None:
        g = min(g, hi)
    g = max(lo, g)
    n = len(x)
    ramp = np.ones(n, dtype=np.float32)
    r = min(sec(0.6), n // 2)
    if r > 2:
        ramp[:r] = np.linspace(1.0, g, r, dtype=np.float32) ** 0 + g  # мгновенно, без клика
        ramp[-r:] = g
    else:
        ramp[:] = g
    return x * ramp[:n, None]


def limit_peak(x, ceiling_db=-1.5, knee=0.12):
    """Мягкий лимитер: ниже колена — линейно, выше — сферическая компрессия.

    Сферическая формула строит непрерывную «крышу»: выход плавно подходит
    к потолку снизу и никогда его не превышает.
    """
    c = 10 ** (ceiling_db / 20.0)
    t = 10 ** ((ceiling_db - knee) / 20.0)     # точка колена
    a = np.abs(x)
    y = x.copy()
    out = a <= t
    if np.any(~out):
        aa = a[~out]
        y[~out] = np.sign(x[~out]) * (t + (c - t) * np.tanh((aa - t) / (c - t)))
    return y


# ---------------------------------------------------------------- партитура
NOTE = {"A1": 55.0, "C2": 65.41, "D2": 73.42, "E2": 82.41, "F2": 87.31, "G2": 98.0,
        "A2": 110.0, "B2": 123.47, "C3": 130.81, "D3": 146.83, "E3": 164.81, "F3": 174.61,
        "G3": 196.0, "A3": 220.0, "B3": 246.94, "C4": 261.63, "D4": 293.66, "E4": 329.63,
        "F4": 349.23, "G4": 392.0, "A4": 440.0, "B4": 493.88, "C5": 523.25, "D5": 587.33,
        "E5": 659.25, "F5": 698.46, "G5": 783.99, "A5": 880.0, "C6": 1046.5}

CHORDS = {
    "Am": ["A2", "C3", "E3", "A3"],
    "F":  ["F2", "A2", "C3", "F3"],
    "C":  ["C3", "E3", "G3", "C4"],
    "G":  ["G2", "B2", "D3", "G3"],
    "Dm": ["D3", "F3", "A3", "D4"],
    "Em": ["E2", "G3", "B3", "E4"],
}


def build(timing):
    total = float(timing["total"])
    N = sec(total) + sec(1.0)
    music = np.zeros((N, 2), dtype=np.float32)

    lines = {l["id"]: l for l in timing["lines"]}
    acts = timing["acts"]
    act = {a["act"]: a for a in acts}

    # ---------- АКТ I: дрон, виолончель, сердцебиение
    n = sec(act[2]["start"] + 0.4)
    drone = (sine(36, n) * 0.5 + sine(55, n) * 0.22 + sine(110.0 * 1.002, n) * 0.08
             + onepole_lp(noise(n), 120) * 0.10)
    t = np.arange(n, dtype=np.float32) / SR
    drone *= np.clip(t / 2.5, 0, 1) * (1-0.25*np.clip((t-11)/3.0, 0, 1))
    place(music, 0.0, drone.astype(np.float32) * 0.20)
    # одинокая виолончель — мелодия акта I (ля-минор)
    for t0, f, d, a in [(2.2, NOTE["A2"], 3.2, 0.20), (5.4, NOTE["G2"], 2.6, 0.17),
                        (8.2, NOTE["F2"], 3.0, 0.17), (11.2, NOTE["E2"], 3.0, 0.20)]:
        place(music, t0, strings(f, d, amp=a, a=0.5, r=1.0), pan=-0.15)
    for b in np.arange(0.8, act[2]["start"], 60 / 62):
        place(music, b, heartbeat(b, amp=0.35, dur=0.9))
    # шёпот: воздушный слой
    place(music, 1.0, bandpass(noise(sec(12)), 900, 400) * np.linspace(0, 0.03, sec(12), dtype=np.float32))

    # ---------- переход в АКТ II: обратный свелл + удар
    place(music, act[2]["start"] - 1.9, riser(1.9, amp=0.28), pan=0.1)
    place(music, act[2]["start"], impact(0.55))

    # ---------- АКТ II: пиано-остинато, струнные, арпеджио
    t0, t1 = act[2]["start"], act[3]["start"]
    prog2 = ["Am", "F", "Am", "F"]
    bar = 2.6
    i = 0
    tt = t0 + 0.2
    while tt < t1 + 1.0:
        ch = CHORDS[prog2[i % len(prog2)]]
        place(music, tt, pad([NOTE[x] for x in ch], bar + 0.4, amp=0.11, a=1.2, cutoff=1800))
        # пиано-остинато: 8 восьмых по тонам аккорда
        seq = [ch[0], ch[2], ch[1], ch[3], ch[2], ch[1], ch[3], ch[2]]
        for k, nt in enumerate(seq):
            place(music, tt + k * bar / 8, piano(NOTE[nt] * 2, 1.1, vel=0.16),
                  pan=-0.2 if k % 2 else 0.2)
        # высокое арпеджио, входит со второй половины
        if tt > t0 + 5:
            for k, nt in enumerate([ch[3], ch[2], ch[3], ch[1]]):
                place(music, tt + 0.35 + k * 0.33, piano(NOTE[nt] * 4, 0.9, vel=0.07), pan=0.35)
        tt += bar
        i += 1
    # виолончель ведёт тему дальше
    for t0v, f, d in [(t0 + 2.0, NOTE["E3"], 3.0), (t0 + 6.0, NOTE["D3"], 3.0),
                      (t0 + 10.0, NOTE["C3"], 4.0), (t0 + 15.0, NOTE["B2"], 2.6)]:
        place(music, t0v, strings(f, d, amp=0.13, a=0.6, r=0.8), pan=-0.25)

    # ---------- АКТ III: ритм, бас-пульс, барабаны, полный оркестр
    t0, t1 = act[3]["start"], act[4]["start"]
    prog3 = ["C", "G", "Am", "F"]
    bar = 2.4                      # 100 bpm
    tt, i = t0 + 0.1, 0
    while tt < t1 + 0.6:
        ch = CHORDS[prog3[i % 4]]
        place(music, tt, pad([NOTE[x] for x in ch], bar, amp=0.10, a=0.35, cutoff=2600))
        place(music, tt, brass(NOTE[ch[0]] / 2, bar * 0.9, amp=0.09))
        seq = [ch[0], ch[1], ch[2], ch[3], ch[2], ch[1], ch[0], ch[2],
               ch[1], ch[2], ch[3], ch[1], ch[2], ch[3], ch[1], ch[0]]
        for k, nt in enumerate(seq):
            place(music, tt + k * bar / 16, piano(NOTE[nt] * 2, 0.7, vel=0.12),
                  pan=(-0.3 if k % 2 else 0.3))
        # бас-пульс
        for k in range(4):
            place(music, tt + k * bar / 4, sine(NOTE[ch[0]] / 2, sec(0.28)) * np.exp(
                -np.arange(sec(0.28)) / SR * 8).astype(np.float32) * 0.22)
        # барабаны
        for k in range(4):
            place(music, tt + k * bar / 4, taiko(amp=0.10 + 0.03 * (k == 0)))
        for k in range(2, 8):
            b = tt + k * bar / 8
            place(music, b, bandpass(noise(sec(0.12)), 3200, 1800) * 0.03)
        tt += bar
        i += 1
    # кульминационная мелодия акта III
    mel = [(t0 + 1.0, "E4", 1.8), (t0 + 3.0, "G4", 1.8), (t0 + 5.2, "A4", 2.4),
           (t0 + 8.0, "G4", 1.8), (t0 + 10.0, "E4", 1.8), (t0 + 12.2, "D4", 2.4),
           (t0 + 15.0, "C4", 2.0), (t0 + 17.4, "D4", 2.0), (t0 + 19.8, "E4", 3.2),
           (t0 + 24.0, "G4", 2.0), (t0 + 26.4, "A4", 2.6)]
    for t0m, nt, d in mel:
        place(music, t0m, brass(NOTE[nt], d, amp=0.11), pan=0.15)

    # ---------- АКТ IV: кульминация, тайко на глаголах, хор
    t0, t1 = act[4]["start"], act[5]["start"]
    place(music, t0 - 1.4, riser(1.4, amp=0.32))
    place(music, t0, impact(0.6))
    prog4 = ["F", "C", "G", "Am", "F", "C"]
    bar = 2.4
    tt, i = t0, 0
    while tt < t1 - 0.1:
        ch = CHORDS[prog4[i % len(prog4)]]
        place(music, tt, pad([NOTE[x] for x in ch] + [NOTE[x] * 2 for x in ch[1:]], bar, amp=0.13, a=0.5, cutoff=3600))
        place(music, tt, brass(NOTE[ch[0]] / 2, bar * 0.95, amp=0.12))
        place(music, tt, choir([NOTE[x] * 2 for x in ch[:3]], bar, amp=0.10, a=0.7, r=0.8))
        for k in range(8):
            place(music, tt + k * bar / 8, taiko(amp=0.13 if k % 2 == 0 else 0.08))
        for k, nt in enumerate([ch[0], ch[2], ch[1], ch[3]] * 2):
            place(music, tt + k * bar / 8, piano(NOTE[nt] * 2, 0.6, vel=0.14), pan=(-0.25 if k % 2 else 0.25))
        tt += bar
        i += 1
    for t0m, nt, d in [(t0 + 0.3, "A4", 2.2), (t0 + 2.7, "C5", 2.2), (t0 + 5.1, "D5", 2.6),
                       (t0 + 8.0, "C5", 2.0), (t0 + 10.4, "A4", 2.0), (t0 + 12.6, "G4", 1.6)]:
        place(music, t0m, brass(NOTE[nt], d, amp=0.12), pan=0.1)
    # удары на глаголах + глитч-вспышки
    for gid in ["m4_02", "m4_03", "m4_04", "m4_05"]:
        tl = lines[gid]
        place(music, tl["start"] - 0.06, taiko(amp=0.42))
        place(music, tl["start"] - 0.02, impact(0.30, dur=1.2))
        place(music, tl["start"] - 0.5, riser(0.5, amp=0.16), pan=-0.2)
    # тишина после «Веди»: 2 секунды реального воздуха
    silence_from = lines["m4_05"]["end"] + 0.05
    silence_to = act[5]["start"] - 0.15
    if silence_to > silence_from:
        place(music, silence_from, onepole_lp(noise(sec(silence_to - silence_from)), 300) * 0.012)

    # ---------- АКТ V: клятва
    t0, t1 = act[5]["start"], total
    place(music, t0 - 0.3, impact(0.45))
    place(music, t0, pad([NOTE["A2"], NOTE["E3"], NOTE["A3"]], 4.2, amp=0.12, a=0.8, cutoff=2200))
    place(music, t0 + 0.4, strings(NOTE["A3"], 4.0, amp=0.12, a=0.7, r=1.4), pan=-0.2)
    # «Я умножу тебя» — хоровой свелл
    tl = lines["m5_02"]
    place(music, tl["start"] - 0.2, choir([NOTE["A3"], NOTE["C4"], NOTE["E4"], NOTE["A4"]], 4.6, amp=0.16, a=0.9, r=2.0))
    place(music, tl["start"], impact(0.28, dur=2.0))
    # финал: аккорд C-add9, длинный хвост
    tl2 = lines["m5_04"]
    final_from = tl2["start"]
    place(music, final_from - 0.1, impact(0.5, dur=3.4))
    tail = max(4.0, t1 - final_from + 1.0)
    place(music, final_from, choir([NOTE["C4"], NOTE["E4"], NOTE["G4"], NOTE["D5"]], tail, amp=0.13, a=0.4, r=tail * 0.7))
    place(music, final_from, pad([NOTE["C3"], NOTE["G3"], NOTE["E4"], NOTE["C5"]], tail, amp=0.10, a=0.6, cutoff=2400))
    for nt, d in [("C4", 3.0), ("E4", 3.0), ("G4", 3.0), ("C5", 4.0)]:
        place(music, final_from + 0.3, piano(NOTE[nt], d, vel=0.16))
    # финальные пиано-точки
    for k, (dt, nt) in enumerate([(0.0, "G4"), (0.9, "C5"), (1.9, "E5")]):
        place(music, final_from + 2.0 + dt, piano(NOTE[nt], 3.2, vel=0.11), pan=0.2)



    music /= max(1e-6, np.max(np.abs(music)))
    wet = reverb(music, wet=0.30, decay=2.4, predelay=0.035)
    music = music * 0.82 + wet
    print(f"dry+wet ok, peak {np.max(np.abs(music)):.3f}")

    # выравнивание актов ПОСЛЕ реверба: у каждого своя целевая громкость,
    # иначе длинные хвосты сглаживают всю драматургию
    targets = {1: -26.0, 2: -23.0, 3: -20.0, 4: -16.5, 5: -22.5}
    for a in timing["acts"]:
        i, j = sec(a["start"]), min(len(music), sec(a["end"]))
        if j - i > SR // 3:
            music[i:j] = ride_gain(music[i:j], targets.get(a["act"], -20.0), hi=10.0)
    # тишина после «Веди» — настоящая тишина: гасим и музыку, и хвост реверба
    # обрыв: 0.12 с спад, дальше абсолютная тишина до начала акта V
    s0 = sec(lines["m4_05"]["end"] + 0.02)
    s1 = sec(act[5]["start"] - 0.02)
    if s1 > s0:
        fade_n = min(sec(0.12), s1 - s0)
        music[s0:s0 + fade_n] *= np.linspace(1.0, 0.0, fade_n, dtype=np.float32).reshape(-1, 1)
        music[s0 + fade_n:s1] *= 0.0
    return music


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default=str(OUT))
    ap.add_argument("--no-duck", action="store_true")
    args = ap.parse_args()

    out = Path(args.out)
    timing = json.loads(TIMING.read_text(encoding="utf-8"))
    music = build(timing)
    if VOICE.exists() and not args.no_duck:
        music = duck(music, VOICE)
        print("дакинг под голос применён")

    # ---- баланс музыка/голос: музыка должна быть на 9 дБ тише голоса,
    # иначе лозунги тонут. Считаем по акту с самым громким голосом.
    vraw = subprocess.run([_ffmpeg(), "-v", "error", "-i", str(VOICE), "-ac", "1",
                           "-ar", str(SR), "-f", "f32le", "-"],
                          capture_output=True).stdout
    vmono = np.frombuffer(vraw, dtype=np.float32)
    pairs = []
    for a in timing["acts"]:
        i, j = sec(a["start"]), sec(a["end"])
        j2 = min(j, len(music), len(vmono))
        if j2 - i > SR:
            pairs.append((rms_db(music[i:j2, 0]), rms_db(vmono[i:j2])))
    if pairs:
        m_avg = float(np.mean([p[0] for p in pairs]))
        v_avg = float(np.mean([p[1] for p in pairs]))
        trim = (v_avg - 9.0) - m_avg
        trim = max(-14.0, min(8.0, trim))
        music *= 10 ** (trim / 20.0)
        print(f"баланс: музыка {m_avg:.1f} → {m_avg + trim:.1f} dBFS, голос {v_avg:.1f} "
              f"(разница {-9.0:.1f} дБ), гейн {trim:+.1f} дБ")

    # ---- громкость программы −16 LUFS: замер -> статический гейн -> лимитер по пику.
    # loudnorm в один проход НЕ используем: он динамически подтягивает тихие акты.
    # масштаб единичный: normalize -> замер -> статический гейн -> мягкий лимитер.
    # На выходе −1.5 dBFS и RMS −23 dBFS (музыка на ~9 дБ тише голоса −14 dBFS),
    # чтобы при суммировании с речью был запас и не срабатывал лимитер.
    peak0 = max(1e-9, float(np.max(np.abs(music))))
    unit = music / peak0
    tmp = out.with_suffix(".tmp.wav")
    _write_wav(tmp, unit * 32767.0)
    lufs = measure_lufs(tmp)
    tmp.unlink()
    gain = max(-6.0, min(14.0, -20.0 - lufs))
    unit *= 10 ** (gain / 20.0)
    print(f"громкость {lufs:.1f} LUFS -> гейн {gain:+.1f} дБ (цель -20 LUFS)")
    norm = limit_peak(unit, -1.5)
    peak = float(np.max(np.abs(norm)))
    print(f"пик после лимитера {20 * np.log10(peak):.2f} dBFS")
    pcm = np.clip(norm * 32767.0, -32768, 32767).astype(np.int16)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(out), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(SR)
        w.writeframes(pcm.tobytes())
    dur = len(pcm) / SR
    print(f"score: {dur:.1f}s -> {out.relative_to(ROOT) if out.is_relative_to(ROOT) else out} ({out.stat().st_size / 1024 / 1024:.1f}MB)")

    # громкость меряем и правим СТАТИЧЕСКИ (одним гейном), иначе loudnorm
    # в один проход динамически подтягивает тихие акты и убивает драматургию
    ff = _ffmpeg()
    mp3 = out.with_suffix(".mp3")
    subprocess.run([ff, "-y", "-v", "error", "-i", str(out),
                    "-c:a", "libmp3lame", "-b:a", "192k", str(mp3)], check=True)
    print(f"mp3: {mp3.name} ({mp3.stat().st_size / 1024 / 1024:.1f}MB)")


if __name__ == "__main__":
    main()
