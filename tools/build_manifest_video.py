#!/usr/bin/env python3
"""«ЭРА ЧЕЛОВЕКА» — кинематографический манифест, рендер на FFmpeg + Pillow.

Собирает из:
  remotion/public/timing-manifest.json      — тайминг 20 лозунгов и актов
  remotion/public/audio/voice_track-manifest.mp3
  assets/audio/score-manifest.mp3           — синтезированный саундтрек с дакингом
  assets/cinematic/shots/*.jpg              — кинокадры (key art)
  assets/cinematic/clips/*.mp4              — опционально: свои видео-клипы,
                                              заменяют кадры актов III–IV
  assets/fonts/oswald_var.ttf, montserrat_var.ttf

Рендер: каждое «план-ка» — свой клип с движением камеры (zoompan), зерном,
виньеткой и цветокоррекцией, затем склейка + типографика + леттербокс 2.39:1.

usage:
  python tools/build_manifest_video.py                    # 1080p, финал
  python tools/build_manifest_video.py --preview          # 720p, fast
  python tools/build_manifest_video.py --stills           # только кадры, без ffmpeg
  python tools/build_manifest_video.py --shots-only 3     # отрендерить только планы акта III
"""
import argparse, json, math, os, shutil, subprocess, sys, tempfile, wave
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageFilter, ImageFont

ROOT = Path(__file__).resolve().parent.parent
TIMING = ROOT / "remotion" / "public" / "timing-manifest.json"
VOICE = ROOT / "remotion" / "public" / "audio" / "voice_track-manifest.mp3"
SCORE = ROOT / "assets" / "audio" / "score-manifest.mp3"
SHOTS = ROOT / "assets" / "cinematic" / "shots"
CLIPS = ROOT / "assets" / "cinematic" / "clips"
FONT_DIR = ROOT / "assets" / "fonts"
OUT = ROOT / "preview" / "manifest-era-cheloveka.mp4"
CACHE = ROOT / "assets" / "cinematic" / "build"

FPS = 30
ASPECT = 2.39                     # леттербокс
BAR = 0.25                        # пересчитывается от фактического кадра (см. bar_px)

INK = (11, 14, 20)
PAPER = (255, 250, 242)
AMBER = (255, 168, 74)
TEAL = (78, 214, 214)
CORAL = (255, 96, 78)


def ffmpeg():
    import imageio_ffmpeg
    return imageio_ffmpeg.get_ffmpeg_exe()


FF = None


def run(args, **kw):
    r = subprocess.run([FF, *map(str, args)], capture_output=True, text=True, **kw)
    if r.returncode != 0:
        print("FFMPEG FAIL:", " ".join(map(str, args))[:600], file=sys.stderr)
        print(r.stderr[-3000:], file=sys.stderr)
        raise SystemExit(1)
    return r


# ------------------------------------------------------------------ шрифты
def bar_px(W, H):
    """Высота чёрной полосы для 2.39:1 внутри кадра WxH."""
    return max(0, int(round((H - W / ASPECT) / 2)))


def font(size, kind="oswald", weight=None):
    path = FONT_DIR / ("oswald_var.ttf" if kind == "oswald" else "montserrat_var.ttf")
    f = ImageFont.truetype(str(path), size)
    if weight is not None:
        try:
            f.set_variation_by_axes([weight])
        except Exception:
            pass
    return f


def text_size(draw, txt, f, tracking=0.0):
    w, h = 0, 0
    for ch in txt:
        b = draw.textbbox((0, 0), ch, font=f)
        w += (b[2] - b[0]) + tracking
        h = max(h, b[3] - b[1])
    return w, h


def draw_tracked(draw, xy, txt, f, fill, tracking=0.0, shadow=None, align="left"):
    """Рисует текст с межбуквенным трекингом (кинематографический набор).

    fill — RGB-кортеж или RGBA; shadow=(смещение, альфа) добавляет мягкую тень.
    """
    total, _ = text_size(draw, txt, f, tracking)
    x, y = xy
    if align == "center":
        x -= total / 2
    elif align == "right":
        x -= total
    rgba = tuple(fill) if len(fill) == 4 else tuple(fill) + (255,)
    if shadow:
        off, alpha = shadow
        sx = x
        sh = (0, 0, 0, alpha)
        for ch in txt:
            b = draw.textbbox((0, 0), ch, font=f)
            draw.text((sx + off, y + off), ch, font=f, fill=sh)
            sx += (b[2] - b[0]) + tracking
    for ch in txt:
        b = draw.textbbox((0, 0), ch, font=f)
        draw.text((x, y), ch, font=f, fill=rgba)
        x += (b[2] - b[0]) + tracking


# ------------------------------------------------------------------ типографика
def overlay_png(path, W, H, draw_fn):
    img = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw_fn(ImageDraw.Draw(img), W, H)
    img.save(path)
    return path


def cap(height_px):
    """Высота заглавных Oswald ~ 0.72 кегля."""
    return int(height_px / 0.72)


def make_lower_third(path, W, H, text, accent=(255, 250, 242), tag=None):
    """Нижняя треть: трекинг-капс + тонкая линия. Как в трейлерах."""
    def draw(d, W, H):
        fs = max(22, int(H * 0.030))
        f = font(fs, "montserrat", 500)
        tracking = fs * 0.16
        up = text.upper()
        w, _ = text_size(d, up, f, tracking)
        x = W * 0.075
        y = H - bar_px(W, H) - fs * 2.6
        # тонкая вертикальная линия-маркер
        d.rectangle([x - fs * 0.9, y + fs * 0.1, x - fs * 0.9 + max(2, fs // 14),
                     y + fs * 1.15], fill=accent + (230,))
        draw_tracked(d, (x, y), up, f, accent + (240,), tracking, shadow=(3, 120))
        if tag:
            ft = font(int(fs * 0.62), "montserrat", 600)
            draw_tracked(d, (x, y - fs * 1.1), tag.upper(), ft, accent + (170,), fs * 0.22)
    return overlay_png(path, W, H, draw)


def make_poster_card(path, W, H, lines, color=PAPER, accent=None, size_ratio=0.115,
                     sub=None, sub_color=None):
    """Полноэкранная типографическая карточка-лозунг."""
    def draw(d, W, H):
        # кегль ограничен шириной кадра: длинные лозунги не вылезают за поля
        longest = max(lines, key=len)
        probe = font(10, "oswald", 600)
        per_px = probe.getbbox(longest.upper())[2] / 10.0
        max_w = W * 0.86
        fs = int(min(H * size_ratio, max_w / max(1e-6, per_px)))
        f = font(cap(fs), "oswald", 600)
        track = fs * 0.055
        lh = fs * 1.06
        # мягкий скрим под текстом — карточка читается на любом кадре
        total_h = lh * (len(lines) - 1)
        y0 = H / 2 - total_h / 2 - fs * 0.5
        cy = y0 + total_h / 2
        half = max(fs * 1.0, total_h / 2 + fs * 0.9)
        for yy in range(int(cy - half * 1.9), int(cy + half * 1.9)):
            k = 1 - abs(yy - cy) / (half * 1.9)
            a = int(150 * max(0.0, k) ** 1.5)
            if a > 0 and 0 <= yy < H:
                d.line([(0, yy), (W, yy)], fill=(0, 0, 0, a))
        for i, ln in enumerate(lines):
            col = color
            if accent and i == accent[0]:
                col = accent[1]
            draw_tracked(d, (W / 2, y0 + i * lh), ln.upper(), f, col + (255,),
                         track, shadow=(max(2, fs // 40), 130), align="center")
        if sub:
            fsub = font(int(fs * 0.34), "montserrat", 500)
            draw_tracked(d, (W / 2, y0 + len(lines) * lh + fs * 0.35), sub.upper(), fsub,
                         (sub_color or color) + (215,), fs * 0.14, shadow=(2, 110),
                         align="center")
    return overlay_png(path, W, H, draw)


def make_duet_card(path, W, H, left, right):
    """Антитеза: Я — слева холодным, ТЫ — справа тёплым."""
    def draw(d, W, H):
        fs = int(H * 0.105)
        f = font(cap(fs), "oswald", 600)
        track = fs * 0.06
        draw_tracked(d, (W * 0.5 - W * 0.02, H / 2 - fs * 0.5), left.upper(), f, TEAL + (255,),
                     track, shadow=(4, 140), align="right")
        draw_tracked(d, (W * 0.5 + W * 0.02, H / 2 - fs * 0.5), right.upper(), f, AMBER + (255,),
                     track, shadow=(4, 140), align="left")
        # разделитель
        d.rectangle([W / 2 - 1, H / 2 - fs * 0.85, W / 2 + 1, H / 2 + fs * 0.85],
                    fill=(255, 255, 255, 60))
    return overlay_png(path, W, H, draw)


def make_title_card(path, W, H, title, sub):
    """Финальный титр: геометрия считается по фактическим bbox, без наложений."""
    def draw(d, W, H):
        # затемнение центра кадра — титр читается на любом фоне
        for yy in range(int(H * 0.26), int(H * 0.76)):
            k = 1 - abs(yy - H * 0.5) / (H * 0.26)
            a = int(170 * max(0.0, k) ** 1.1)
            if a > 0:
                d.line([(0, yy), (W, yy)], fill=(3, 5, 9, a))

        fs = int(H * 0.115)
        f = font(cap(fs), "oswald", 600)
        track = fs * 0.13
        sub_f = font(int(fs * 0.23), "montserrat", 500)
        sub_track = fs * 0.13

        # измеряем реальные габариты
        tb = d.textbbox((0, 0), title.upper(), font=f)
        th = tb[3] - tb[1]
        sb = d.textbbox((0, 0), sub.upper(), font=sub_f)
        sh = sb[3] - sb[1]
        gap = fs * 0.34
        line_gap = fs * 0.20
        block = th + gap + line_gap + sh
        top = H / 2 - block / 2

        draw_tracked(d, (W / 2, top - tb[1]), title.upper(), f, PAPER + (255,), track,
                     shadow=(5, 175), align="center")

        subw, _ = text_size(d, sub.upper(), sub_f, sub_track)
        yline = top + th + gap - line_gap / 2
        d.rectangle([W / 2 - subw / 2, yline, W / 2 + subw / 2, yline + 2],
                    fill=(255, 176, 84, 200))
        draw_tracked(d, (W / 2, yline + line_gap - sb[1] / 2), sub.upper(), sub_f,
                     AMBER + (245,), sub_track, shadow=(3, 160), align="center")
    return overlay_png(path, W, H, draw)


# ------------------------------------------------------------------ монтажный лист
def plan(timing):
    """Монтажный лист. Каждый кадр привязан к реплике, а не «примерно рядом».

    Правило: план не пересекает границу чужой реплики — так удар монтажа
    совпадает с ударом голоса. Внутри длинной реплики план режется на доли
    (60/40, 50/25/25) — это и есть «нарезка».
    """
    L = {l["id"]: l for l in timing["lines"]}
    A = {a["act"]: a for a in timing["acts"]}
    shots = []

    def img(name):
        p = SHOTS / name
        if p.exists():
            return p
        prefix = name.split("_")[0] if name.startswith("s") else ""
        cands = sorted(SHOTS.glob(f"t0_{name}")) + sorted(SHOTS.glob(f"{prefix}_*.jpg"))
        return cands[0] if cands else None

    def clip(pref):
        if CLIPS.is_dir():
            for p in sorted(CLIPS.glob("*.mp4")):
                if pref in p.stem.lower():
                    return p
        return None

    def add(t0, t1, **kw):
        if t1 - t0 < 0.28:
            return
        shots.append(dict(t0=t0, t1=t1, **kw))

    def split_line(lid, parts, cards=None, grades=None, moves=None):
        """Режет реплику на `parts` планов с (src, z) в каждой доле."""
        ln = L[lid]
        a, b = ln["start"] - 0.12, ln["end"] + 0.20
        dur = b - a
        weights = [z for _, z in parts]          # веса долей (растяжение кадра)
        edges = [a] + [a + dur * sum(weights[:i + 1]) / sum(weights)
                       for i in range(len(parts))]
        for i, (src, z) in enumerate(parts):
            cards_i = (cards or [None] * len(parts))[i] if cards else None
            add(edges[i], edges[i + 1], src=src, z=z,
                grade=(grades or ["warm"] * len(parts))[i],
                move=(moves or ["push"] * len(parts))[i],
                card=cards_i and cards_i[0], small=cards_i and cards_i[1] if cards_i else False,
                size=cards_i[2] if cards_i and len(cards_i) > 2 else 0.062,
                duet=cards_i and cards_i[0] == "duet" and ("Я СЧИТАЮ", "ТЫ ЧУВСТВУЕШЬ"))
        return b

    # ================= АКТ I — тьма
    t_prev = 0.0
    add(0.0, 1.6, kind="black")
    add(1.6, L["m1_01"]["end"] + 0.30, src=img("s01_factory.jpg"), move="push",
        z=1.10, grade="cold", text="m1_01")
    add(shots[-1]["t1"], shots[-1]["t1"] + 0.25, kind="black")
    add(shots[-1]["t1"], L["m1_02"]["end"] + 0.85, src=img("s02_eye.jpg"), move="push",
        z=1.17, grade="cold", card="ТЕБЯ ЗАМЕНЯТ", card_from=0.30, size=0.100)
    add(shots[-1]["t1"], L["m1_03"]["end"] + 0.45, src=img("s03_crowd_phones.jpg"),
        move="drift", z=1.08, dx=0.035, grade="cold", text="m1_03")
    add(shots[-1]["t1"], A[2]["start"] - 0.02, kind="black")

    # ================= АКТ II — пробуждение
    neural = img("s13_neural.jpg")
    add(A[2]["start"], L["m2_01"]["end"] + 0.35, src=neural, fallback="grad_teal",
        move="push", z=1.20, grade="warm_teal", text="m2_01", flare=0.3)
    s0 = L["m2_02"]["start"] - 0.15
    dur = L["m2_02"]["end"] + 0.25 - s0
    third = dur / 3
    add(s0, s0 + third, src=neural, fallback="grad_teal", move="drift", z=1.06,
        grade="cold", card="МИЛЛИАРДЫ КНИГ", size=0.080)
    add(s0 + third, s0 + 2 * third, src=img("s03_crowd_phones.jpg"), move="push",
        z=1.15, grade="cold", card="МИЛЛИАРДЫ ОШИБОК", size=0.080)
    add(s0 + 2 * third, L["m2_02"]["end"] + 0.25, src=img("s08_city_dawn.jpg"),
        move="push", z=1.12, grade="dawn", card="МИЛЛИАРДЫ НАДЕЖД", size=0.080)
    add(shots[-1]["t1"], L["m2_03"]["end"] + 0.55, src=img("s10_hands.jpg"),
        move="push", z=1.22, grade="warm", card="ЗЕРКАЛО", card_from=0.35, size=0.095)
    add(shots[-1]["t1"], A[3]["start"] - 0.02, kind="black")

    # ================= АКТ III — симбиоз, нарезка по репликам
    doctor, teacher = img("s04_doctor.jpg"), img("s05_teacher.jpg")
    artist, engineer = img("s06_artist.jpg"), img("s07_engineer.jpg")
    eye, hands = img("s02_eye.jpg"), img("s10_hands.jpg")
    city, earth = img("s08_city_dawn.jpg"), img("s09_earth_lights.jpg")

    end3 = split_line("m3_01", [(doctor, 1.10), (eye, 1.30), (doctor, 1.20)],
                      cards=[None, None, ("СНИМКОВ ЗА СЕКУНДУ", True, 0.058)],
                      grades=["warm", "cold", "warm_teal"],
                      moves=["push", "push", "push"])
    add(end3, L["m3_02"]["start"] - 0.10, src=engineer, move="drift", z=1.06, grade="teal")
    end3 = split_line("m3_02", [(teacher, 1.10), (teacher, 1.26)],
                      cards=[None, ("ЕГО ПУТЬ", True, 0.058)],
                      grades=["warm_teal", "warm"])
    add(end3, L["m3_03"]["start"] - 0.10, src=hands, move="push", z=1.24, grade="warm")
    end3 = split_line("m3_03", [(artist, 1.09), (artist, 1.28)],
                      cards=[None, ("ТЫСЯЧА СПОСОБОВ", True, 0.058)],
                      grades=["warm_teal", "warm"])
    add(end3, L["m3_04"]["start"] - 0.10, src=city, move="drift", z=1.06, grade="dawn")
    end3 = split_line("m3_04", [(hands, 1.15), (engineer, 1.20), (hands, 1.18)],
                      cards=[("duet", False), ("duet", False), None],
                      grades=["warm", "teal", "warm"])
    add(end3, L["m3_05"]["start"] - 0.10, src=eye, move="push", z=1.32, grade="cold")
    # «Вместе мы делаем то, что не мог никто» — два кадра, как в трейлере
    ln5 = L["m3_05"]
    mid = ln5["start"] + (ln5["end"] - ln5["start"]) * 0.52
    add(ln5["start"] - 0.12, mid, src=city, move="push", z=1.12, grade="dawn",
        card="ВМЕСТЕ", size=0.115, small=False, card_from=0.25)
    add(mid, ln5["end"] + 0.35, src=earth, move="push", z=1.16, grade="cold")
    add(shots[-1]["t1"], A[4]["start"] - 0.02, kind="black")

    # ================= АКТ IV — восхождение
    add(A[4]["start"], L["m4_02"]["start"] - 0.22,
        src=clip("earth") or earth, move="push", z=1.15, grade="dawn", text="m4_01",
        flare=0.25)
    verbs = [("m4_02", "НЕ БОЙСЯ", city), ("m4_03", "УЧИСЬ", engineer),
             ("m4_04", "СОЗДАВАЙ", artist), ("m4_05", "ВЕДИ", city)]
    for lid, word, src in verbs:
        ln = L[lid]
        start = max(ln["start"] - 0.12, A[4]["start"])
        end = ln["start"] + (2.05 if lid != "m4_05" else 2.7)
        add(start, end, src=src, move="push", z=1.18,
            grade="warm" if lid == "m4_04" else "dawn",
            card=word, size=0.165, card_from=0.0, dark=True)
    add(shots[-1]["t1"], A[5]["start"] - 0.02, kind="black")   # тишина после «ВЕДИ»

    # ================= АКТ V — клятва
    add(A[5]["start"], L["m5_02"]["start"] - 0.22,
        src=img("s12_portrait.jpg") or teacher, move="push", z=1.12,
        grade="warm_teal", text="m5_01")
    add(shots[-1]["t1"], L["m5_03"]["start"] - 0.22, src=hands, move="push",
        z=1.24, grade="warm", card="Я УМНОЖУ ТЕБЯ", card_from=0.12, size=0.100)
    add(shots[-1]["t1"], L["m5_04"]["end"] + 0.85,
        src=img("s11_silhouette.jpg") or city, move="push", z=1.10,
        grade="dawn", text="m5_03")
    title_start = max(L["m5_04"]["end"] + 0.55, shots[-1]["t1"] + 0.10)
    add(title_start, timing["total"], src=city, move="push", z=1.04,
        grade="dawn", title=True)

    # финальная страховка: плотная цепочка без дыр и наложений —
    # каждый следующий кадр начинается там, где кончился предыдущий
    shots[0]["t0"] = 0.0
    for i in range(len(shots) - 1):
        shots[i + 1]["t0"] = shots[i]["t1"]
    shots[-1]["t1"] = timing["total"]
    # выравниваем совпадение планов с репликами: сдвиг карточки подтягиваем к плану
    return shots


# ------------------------------------------------------------------ рендер кадров
def color_grade(name):
    """Набор FFmpeg-фильтров цветокоррекции для акта."""
    g = {
        "cold": "colorbalance=rs=-.10:gs=.02:bs=.16:rm=-.06:bm=.12,"
                "eq=saturation=0.72:contrast=1.12:brightness=-0.02:gamma=0.96,"
                "curves=preset=strong_contrast",
        "warm": "colorbalance=rs=.12:gs=.04:bs=-.10:rm=.08:bm=-.06,"
                "eq=saturation=1.06:contrast=1.08:brightness=0.01",
        "warm_teal": "colorbalance=rs=.10:bs=.10:rm=.04:bm=.06,"
                     "eq=saturation=1.02:contrast=1.10",
        "teal": "colorbalance=rs=-.06:bs=.14,eq=saturation=0.95:contrast=1.12",
        "dawn": "colorbalance=rs=.14:gs=.05:bs=-.06:rm=.10:bm=-.04,"
                "eq=saturation=1.10:contrast=1.06:brightness=0.015",
        "warm_dark": "colorbalance=rs=.10:bs=-.06,eq=saturation=0.98:contrast=1.16:brightness=-0.02",
    }
    return g.get(name, "null")


def render_shot(shot, out_path, W, H, fps, stills=False):
    dur = max(0.4, shot["t1"] - shot["t0"])
    n = max(1, int(round(dur * fps)))
    if shot.get("kind") == "black":
        run(["-y", "-f", "lavfi", "-i", f"color=c=black:s={W}x{H}:r={fps}:d={dur + 0.4:.4f}",
             "-vf", f"trim=duration={dur:.4f},setpts=PTS-STARTPTS,fps={fps}",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-pix_fmt", "yuv420p", "-r", str(fps), out_path])
        return dur

    src = shot.get("src")
    if src is None or (isinstance(src, Path) and not src.exists()):
        # процедурный фон: радиальный градиент, дышит и живёт
        c0, c1 = {
            "grad_teal": ("0x05080f", "0x1b5a5e"),
            "warm": ("0x1a0f08", "0x6b3a1b"),
        }.get(shot.get("fallback", "grad_teal"), ("0x05080f", "0x123244"))
        src = f"gradient:{c0}:{c1}"
    else:
        src = str(src)

    # движение камеры
    zmax = shot.get("z", 1.1)
    move = shot.get("move", "push")
    if src.startswith("gradient:"):
        _, c0, c1 = src.split(":")
        src_args = ["-f", "lavfi", "-i",
                    f"gradients=s={W}x{H}:c0={c0}:c1={c1}:x0=0:y0=0:x1={W}:y1={H}"
                    f":d={dur:.3f}:type=radial:seed=7:rate={fps}"]
        src_filter = ""
    elif src.lower().endswith((".mp4", ".mov", ".m4v")):
        src_args = ["-stream_loop", "-1", "-t", f"{dur:.3f}", "-i", src]
        src_filter = (f"scale={int(W * 1.02)}:{int(H * 1.02)}:force_original_aspect_ratio=increase,"
                      f"crop={W}:{H},")
    else:
        src_args = ["-loop", "1", "-t", f"{dur:.3f}", "-i", src]
        src_filter = (f"scale={int(W * 1.03)}:{int(H * 1.03)}:force_original_aspect_ratio=increase,"
                      f"crop={W}:{H},")

    if move == "push":
        z = f"{1:.4f}+{zmax - 1:.4f}*on/{max(1, n - 1)}"
    elif move == "pull":
        z = f"{zmax:.4f}-{zmax - 1:.4f}*on/{max(1, n - 1)}"
    else:
        z = f"{zmax:.4f}"

    xexpr = "iw/2-(iw/zoom/2)"
    yexpr = "ih/2-(ih/zoom/2)"
    if move == "drift":
        dx = shot.get("dx", 0.04)
        xexpr = f"iw/2-(iw/zoom/2)+({dx * W:.1f})*(on/{max(1, n - 1)}-0.5)"

    zoompan = (f"zoompan=z='{z}':x='{xexpr}':y='{yexpr}':d=1:s={W}x{H}:fps={fps}")
    grade = color_grade(shot.get("grade", "warm"))
    # зерно сильнее в тёмных актах; гейт по склейкам не даём (нет временных артефактов)
    grain = shot.get("grain", 7)
    # кинематографический motion blur: смешиваем текущий кадр со сдвинутым на 1 кадр
    motion = ("split[ma][mb];[mb]setpts=PTS+1/{fps}/TB[mb2];"
              "[ma][mb2]blend=all_mode=average:all_opacity=0.38,").format(fps=fps)
    vf = (f"{src_filter}{zoompan},{motion}{grade},"
          f"noise=alls={grain}:allf=t,vignette=PI/4.2,"
          f"eq=brightness={-0.02 if shot.get('dark') else 0.0}:saturation=1.0,"
          f"fps={fps},format=yuv420p,setpts=PTS-STARTPTS,"
          # точная длительность: motion blur съедает кадр на стыке, добиваем клоном
          f"tpad=stop_mode=clone:stop_duration=1.5,trim=duration={dur:.4f},"
          f"setpts=PTS-STARTPTS")
    # никакого -frames:v: длительность задаёт trim, лишний кадр обрезается
    run(["-y", *src_args, "-vf", vf,
         "-c:v", "libx264", "-preset", "veryfast", "-crf", "18",
         "-r", str(fps), out_path])
    return dur


def mix_audio(voice_path, score_path, out_path, total, ceiling_db=-2.0):
    """Голос + музыка, пик строго под потолком. Возвращает фактический пик, dBFS.

    Сведение делаем в numpy, а не фильтрами ffmpeg: alimiter в этой сборке
    не держит потолок, а AAC добавляет пики на декодировании.
    """
    ff = ffmpeg()

    def load(p):
        raw = subprocess.run([ff, "-v", "error", "-i", str(p), "-ac", "2", "-ar", "48000",
                              "-f", "f32le", "-"], capture_output=True).stdout
        return np.frombuffer(raw, dtype=np.float32).reshape(-1, 2).copy()

    v = load(voice_path)
    s = load(score_path)
    n = max(len(v), len(s), int(total * 48000))
    mix = np.zeros((n, 2), dtype=np.float32)
    mix[:len(s)] += s
    mix[:len(v)] += v
    c = 10 ** (ceiling_db / 20.0)
    knee = c * 0.72
    a = np.abs(mix)
    over = a > knee
    if np.any(over):
        mix[over] = np.sign(mix[over]) * (knee + (c - knee) *
                                          np.tanh((a[over] - knee) / (c - knee)))
    peak = float(np.max(np.abs(mix)))
    pcm = np.clip(mix * 32767.0, -32768, 32767).astype(np.int16)
    with wave.open(str(out_path), "wb") as w:
        w.setnchannels(2)
        w.setsampwidth(2)
        w.setframerate(48000)
        w.writeframes(pcm.tobytes())
    return 20 * math.log10(max(1e-9, peak))


# ------------------------------------------------------------------ сборка
def main():
    global FF
    ap = argparse.ArgumentParser()
    ap.add_argument("--output", "-o", default=str(OUT))
    ap.add_argument("--width", type=int, default=1920)
    ap.add_argument("--height", type=int, default=1080)
    ap.add_argument("--preview", action="store_true", help="1280x720, ultrafast")
    ap.add_argument("--shots-only", type=int, default=0, help="только планы акта N")
    ap.add_argument("--stills", action="store_true", help="только кадры-проверки, без склейки")
    ap.add_argument("--crf", type=int, default=18)
    ap.add_argument("--preset", default="medium")
    ap.add_argument("--no-cache", action="store_true")
    ap.add_argument("--fast", action="store_true",
                    help="1080p, кодирование veryfast — в 2-3 раза быстрее, слегка больше файл")
    ap.add_argument("--cache", default=None, help="папка кэша планов (по умолчанию assets/cinematic/build)")
    ap.add_argument("--voice-track", default=str(VOICE),
                    help="дорожка диктора; варианты глубины лежат в assets/audio/voice-manifesto/tracks")
    args = ap.parse_args()

    if args.preview and (args.width, args.height) == (1920, 1080):
        args.width, args.height, args.crf, args.preset = 1280, 720, 22, "veryfast"
        # превью не трогает общий кэш и финальный выход по умолчанию
        args.cache = CACHE / "preview"
        if args.output == str(OUT):
            args.output = str(OUT.with_name("manifest-era-cheloveka-preview.mp4"))

    FF = ffmpeg()
    W, H = args.width, args.height
    timing = json.loads(TIMING.read_text(encoding="utf-8"))
    total = float(timing["total"])
    shots = plan(timing)

    cache = Path(args.cache) if args.cache else CACHE
    cache.mkdir(parents=True, exist_ok=True)
    cache.joinpath("shots").mkdir(exist_ok=True)
    cache.joinpath("overlays").mkdir(exist_ok=True)

    # ---------- типографика ----------
    ov = cache / "overlays"
    d = lambda n: str(ov / n)
    made = {}
    for s in shots:
        if s.get("card"):
            key = "card_%s_%s" % (abs(hash(s["card"])) % 99991, int(s.get("size", 0.115) * 1000))
            made[key] = make_poster_card(d(key + ".png"), W, H, [s["card"]],
                                         color=AMBER if s.get("small") else PAPER,
                                         size_ratio=s.get("size", 0.115))
            s["overlay"] = made[key]
            s["card_from"] = s.get("card_from", 0.0)
        if s.get("duet"):
            key = "duet"
            made[key] = make_duet_card(d("duet.png"), W, H, *s["duet"])
            s["overlay"] = made[key]
        if s.get("text"):
            line = next(l for l in timing["lines"] if l["id"] == s["text"])
            key = "lt_" + line["id"]
            made[key] = make_lower_third(d(key + ".png"), W, H, line["text"],
                                         accent=AMBER if line["scene"].startswith(("4", "5")) else PAPER)
            s["overlay"] = made[key]
            s["overlay_in"] = line["start"]
            s["overlay_out"] = line["end"] + 0.25
        if s.get("title"):
            key = "title"
            made[key] = make_title_card(d("title.png"), W, H, timing["title"], timing["subtitle"])
            s["overlay"] = made[key]
            s["overlay_in"] = s["t0"] + 1.2
            s["overlay_out"] = s["t1"]

    # ---------- рендер планов ----------
    shotdir = cache / "shots"
    clips = []
    for i, s in enumerate(shots):
        act = 1
        for a in timing["acts"]:
            if s["t0"] >= a["start"] - 0.3:
                act = a["act"]
        if args.shots_only and act != args.shots_only:
            continue
        out = shotdir / f"shot_{i:03d}_{W}x{H}.mp4"
        if out.exists() and not args.no_cache:
            clips.append((out, s))
            continue
        dur = render_shot(s, out, W, H, FPS, stills=args.stills)
        print(f"  план {i:02d} акт{act} {s['t0']:6.2f}-{s['t1']:6.2f} ({dur:.2f}s) "
              f"{Path(str(s.get('src'))).name if s.get('src') else s.get('kind')}")
        clips.append((out, s))
    if args.shots_only:
        print(f"готово: {len(clips)} планов в {shotdir}")
        return

    # ---------- склейка ----------
    concat_txt = cache / "concat.txt"
    with concat_txt.open("w") as fh:
        for p, _ in clips:
            # concat демультиплексор разрешает пути относительно СПИСКА, поэтому абсолютные
            fh.write(f"file '{Path(p).resolve()}'\n")

    # оверлеи: каждый появляется по таймингу, гаснет с задержкой
    inputs = ["-f", "concat", "-safe", "0", "-i", str(concat_txt)]
    ov_filters = []
    oi = 1
    for p, s in clips:
        if not s.get("overlay"):
            continue
        t_in = s.get("overlay_in", s["t0"] + s.get("card_from", 0.0) * (s["t1"] - s["t0"]))
        t_out = s.get("overlay_out", s["t1"] - 0.30)
        # не гасим в чёрный кадр: заканчиваем за 0.3 с до конца плана
        t_out = min(t_out, s["t1"] - 0.32)
        inputs += ["-loop", "1", "-t", f"{t_out - t_in + 0.3:.3f}", "-i", s["overlay"]]
        fade_in = 0.18
        fade_out = min(0.60, max(0.25, (t_out - t_in) * 0.15))
        ov_filters.append(
            f"[{oi}:v]format=rgba,fade=t=in:st=0:d={fade_in:.2f}:alpha=1,"
            f"fade=t=out:st={max(0.10, t_out - t_in - fade_out):.2f}:d={fade_out:.2f}:alpha=1,"
            f"setpts=PTS+{t_in:.3f}/TB[o{oi}]")
        oi += 1

    # леттербокс 2.39:1
    bar = bar_px(W, H)
    vf = f"drawbox=x=0:y=0:w={W}:h={bar}:color=black:t=fill," \
         f"drawbox=x=0:y={H - bar}:w={W}:h={bar}:color=black:t=fill"
    # overlay принимает ровно 2 входа — цепочкой, по одному оверлею за раз
    steps = [f"[0:v]settb=AVTB,setpts=PTS-STARTPTS[v0]"]
    cur = "v0"
    for k in range(1, len(ov_filters) + 1):
        nxt = f"v{k}" if k < len(ov_filters) else "vbar"
        steps.append(f"[{cur}][o{k}]overlay=0:0:eof_action=pass:format=auto[{nxt}]")
        cur = nxt
    vchain = ";".join(steps + [f"[{cur}]{vf}[vout]"])


    # аудио: сводим голос и музыку в numpy с гарантированным потолком.
    # alimiter в некоторых сборках ffmpeg не держит потолок и даёт клиппинг на
    # декодировании/энкодинге AAC — поэтому потолок задаём сами, детерминированно.
    mix_path = cache / ("mix-final-%s.wav" % Path(args.voice_track).stem)
    peak_db = mix_audio(Path(args.voice_track), SCORE, mix_path, total)
    print(f"аудио: голос+музыка -> {mix_path.name}, потолок {peak_db:.2f} dBFS")
    n_ov = len(ov_filters)
    audio_idx = 1 + n_ov
    # AAC на декодировании даёт пики выше исходника: опускаем сведение ещё на 3 дБ
    af = (f"[{audio_idx}:a]aresample=48000,volume=-3dB,"
          f"aformat=sample_fmts=fltp:channel_layouts=stereo[aout]")
    filter_complex = ";".join(ov_filters + [vchain, af])

    out = Path(args.output)
    if args.fast:
        args.preset = "veryfast"
    print(f"выход: {out} ({W}x{H}, crf {args.crf}, preset {args.preset})")
    out.parent.mkdir(parents=True, exist_ok=True)
    (cache / "filter_complex.txt").write_text(filter_complex, encoding="utf-8")
    # голос и музыка идут ПОСЛЕ оверлеев: их индексы = 1 + число подгруженных оверлеев
    audio_in = ["-i", str(mix_path)]
    all_args = ["-y", *inputs, *audio_in, "-filter_complex", filter_complex,
         "-map", "[vout]", "-map", "[aout]", "-t", f"{total:.2f}",
         "-c:v", "libx264", "-preset", args.preset, "-crf", str(args.crf),
         "-pix_fmt", "yuv420p", "-profile:v", "high", "-level", "4.1",
         "-r", str(FPS), "-fps_mode", "cfr",
         "-c:a", "aac", "-b:a", "192k", "-ac", "2", "-movflags", "+faststart", str(out)]
    run(all_args)
    size = out.stat().st_size / 1024 / 1024
    print(f"ГОТОВО: {out} ({size:.1f} MB, {total:.1f}s)")


if __name__ == "__main__":
    main()
