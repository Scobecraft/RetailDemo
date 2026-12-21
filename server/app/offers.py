"""Reiter „Angebote": Handy-Foto (freigestelltes PNG) hochladen -> einheitliches Hochkant-Video.

Das Handy-PNG ist das zentrale Bild oben im Video. Darunter schreibt der Server die wichtigen
Infos: Überschrift/Gerät, Tarif-Zeile, Preis als Zacken-Störer, Vertragsvorteile als Chips und
optional das Kleingedruckte – kein hineinkopierter Screenshot. Unten die Angebotsdauer. Das Video
kommt in die gewählte(n) Playlist(s). Zu jedem Angebot wird ein „Anzeigen bis"-Datum gespeichert –
ist es abgelaufen, löscht der Server Video + Eintrag automatisch wieder.
"""
import json
import math
import re
import shutil
import subprocess
import threading
import time
import uuid
from datetime import date, datetime
from pathlib import Path
from typing import Callable, Optional

from fastapi import APIRouter, Depends, File, Form, HTTPException, UploadFile

FONT_BOLD = "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf"
FONT_REG = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".heic"}
# Freigestelltes Standard-Handy (transparentes PNG), falls kein eigenes Foto hochgeladen wird
DEFAULT_PHONE = Path(__file__).resolve().parent / "assets" / "iphone16.png"
DUR = 15          # Sekunden je Angebot
FPS = 30
W, H = 1080, 1920  # Hochkant
M = 64             # Seitenrand

# Markenfarben: Anbieter -> (Verlauf oben, Verlauf unten, Textfarbe, Akzentfarbe)
BRANDS = {
    "vodafone": ((0xE6, 0x00, 0x00), (0x8B, 0x00, 0x00), (255, 255, 255), (0xFF, 0x4D, 0x4D)),
    "telekom":  ((0xE2, 0x00, 0x74), (0x66, 0x00, 0x38), (255, 255, 255), (0xFF, 0x4D, 0xB0)),
    "otelo":    ((0xE4, 0x00, 0x3A), (0x7A, 0x00, 0x20), (255, 255, 255), (0xFF, 0x4D, 0x75)),
    "o2":       ((0x00, 0x19, 0xA5), (0x00, 0x08, 0x40), (255, 255, 255), (0x5B, 0x8D, 0xFF)),
    "freenet":  ((0x00, 0xA5, 0xE3), (0x00, 0x4A, 0x6B), (255, 255, 255), (0x6F, 0xD8, 0xFF)),
    "congstar": ((0xFF, 0xDE, 0x00), (0xF5, 0x9C, 0x00), (0x1A, 0x1A, 0x1A), (0xFF, 0xF1, 0x80)),
    "":         ((0xEE, 0x7F, 0x00), (0xA8, 0x56, 0x00), (255, 255, 255), (0xFF, 0xB0, 0x5E)),
}
LABELS = {"vodafone": "Vodafone", "telekom": "Telekom", "otelo": "otelo",
          "o2": "o2", "freenet": "freenet", "congstar": "congstar", "": "Angebot"}


def _font(size: int, bold: bool = True):
    from PIL import ImageFont
    return ImageFont.truetype(FONT_BOLD if bold else FONT_REG, size)


def _text_w(draw, text, font) -> int:
    return int(draw.textbbox((0, 0), text, font=font)[2])


def _wrap(draw, text: str, font, max_w: int):
    """Text an Wortgrenzen auf max. Breite umbrechen -> Liste von Zeilen."""
    words, lines, cur = text.split(), [], ""
    for w in words:
        trial = (cur + " " + w).strip()
        if _text_w(draw, trial, font) <= max_w or not cur:
            cur = trial
        else:
            lines.append(cur)
            cur = w
    if cur:
        lines.append(cur)
    return lines


def _fit_wrapped(draw, text: str, max_w: int, max_h: int, cap: int, floor: int, lh: float = 1.12):
    """Größte Schrift finden, bei der der umbrochene Text in Breite+Höhe passt."""
    for size in range(cap, floor - 1, -2):
        f = _font(size)
        lines = _wrap(draw, text, f, max_w)
        if all(_text_w(draw, ln, f) <= max_w for ln in lines) and len(lines) * size * lh <= max_h:
            return f, lines, size
    f = _font(floor)
    return f, _wrap(draw, text, f, max_w), floor


def _rounded_shadow(base, box, radius, fill, shadow=(0, 0, 0, 110), blur=26, dy=16):
    """Weiße/farbige Karte mit weichem Schlagschatten auf base (RGBA) zeichnen."""
    from PIL import Image, ImageDraw, ImageFilter
    x0, y0, x1, y1 = box
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    sd = ImageDraw.Draw(sh)
    sd.rounded_rectangle((x0, y0 + dy, x1, y1 + dy), radius=radius, fill=shadow)
    sh = sh.filter(ImageFilter.GaussianBlur(blur))
    base.alpha_composite(sh)
    card = ImageDraw.Draw(base)
    card.rounded_rectangle(box, radius=radius, fill=fill)


def _rounded_image(img, radius):
    """Bild mit abgerundeten Ecken als RGBA zurückgeben."""
    from PIL import Image, ImageDraw
    img = img.convert("RGBA")
    mask = Image.new("L", img.size, 0)
    ImageDraw.Draw(mask).rounded_rectangle((0, 0, img.size[0], img.size[1]), radius=radius, fill=255)
    out = Image.new("RGBA", img.size, (0, 0, 0, 0))
    out.paste(img, (0, 0), mask)
    return out


def _mix(a, b, t):
    return tuple(int(a[i] * (1 - t) + b[i] * t) for i in range(3))


def _gradient(top, bot, diag=0.35):
    """Diagonaler Verlauf (vollbild) als RGBA-Image."""
    import numpy as np
    from PIL import Image
    yy = np.linspace(0, 1, H)[:, None]
    xx = np.linspace(0, diag, W)[None, :]
    t = np.clip(yy + xx, 0, 1)
    grad = np.empty((H, W, 3), np.uint8)
    for i in range(3):
        grad[..., i] = (top[i] * (1 - t) + bot[i] * t).astype(np.uint8)
    return Image.fromarray(grad, "RGB").convert("RGBA")


def _fit_resize(img, bw, bh):
    """Bild unter Beibehaltung des Seitenverhältnisses in die Box einpassen (vergrößert
    auch kleine Vorlagen – anders als thumbnail())."""
    from PIL import Image
    iw, ih = img.size
    s = min(bw / iw, bh / ih)
    return img.resize((max(1, round(iw * s)), max(1, round(ih * s))), Image.LANCZOS)


def _upscale_refine(img, target_long=1500):
    """Vorlage automatisch hochskalieren (kleine Bilder) und schärfen/„refinen".
    Alpha bleibt erhalten; Kanten werden leicht geglättet."""
    from PIL import Image, ImageFilter
    img = img.convert("RGBA")
    long = max(img.size)
    if long < target_long:
        s = target_long / long
        img = img.resize((round(img.size[0] * s), round(img.size[1] * s)), Image.LANCZOS)
    r, g, b, a = img.split()
    rgb = Image.merge("RGB", (r, g, b)).filter(ImageFilter.UnsharpMask(radius=2.0, percent=120, threshold=2))
    a = a.filter(ImageFilter.GaussianBlur(0.4))  # harte Freistell-Kante leicht glätten
    return Image.merge("RGBA", (*rgb.split(), a))


def _place_phone(base_size, phone_path, box_w, box_h, final_x, final_y,
                 shadow_alpha=150, blur=36, dx=18, dy=34):
    """Freigestelltes Handy-PNG (Transparenz bleibt erhalten) mit Silhouetten-Schatten
    auf eine eigene, volle Leinwand legen – für die Slide-in-Animation."""
    from PIL import Image, ImageFilter
    try:
        ph = Image.open(phone_path).convert("RGBA")
    except Exception:
        return None, None
    ph = _upscale_refine(ph)                 # automatisch hochskalieren + schärfen
    ph = _fit_resize(ph, box_w, box_h)       # vollständig einpassen (nie abschneiden)
    a = ph.getchannel("A")
    if a.getextrema()[0] >= 250:      # kein transparenter Hintergrund -> Ecken abrunden
        ph = _rounded_image(ph, 40)
        a = ph.getchannel("A")
    fx = final_x if final_x is not None else (base_size[0] - ph.size[0]) // 2  # None = mittig
    fy = final_y
    layer = Image.new("RGBA", base_size, (0, 0, 0, 0))
    shadow = Image.new("RGBA", base_size, (0, 0, 0, 0))
    shadow.paste(Image.new("RGBA", ph.size, (0, 0, 0, shadow_alpha)), (fx + dx, fy + dy), a)
    layer.alpha_composite(shadow.filter(ImageFilter.GaussianBlur(blur)))
    layer.alpha_composite(ph, (fx, fy))
    return layer, (fx, fy, ph.size[0], ph.size[1])


def _starburst(size, points, r_out, r_in, fill):
    from PIL import Image, ImageDraw
    img = Image.new("RGBA", (size, size), (0, 0, 0, 0))
    d = ImageDraw.Draw(img)
    cx = cy = size / 2
    pts = []
    for i in range(points * 2):
        ang = math.pi * i / points - math.pi / 2
        r = r_out if i % 2 == 0 else r_in
        pts.append((cx + r * math.cos(ang), cy + r * math.sin(ang)))
    d.polygon(pts, fill=fill)
    return img


def _stoerer_image(price, top, accent, S=360):
    """Zacken-Preis-Störer als eigenes kleines Bild (mit Schatten) – für die Animation.
    Liefert das CxC-RGBA-Bild (C = S*1,35)."""
    from PIL import Image, ImageDraw, ImageFilter
    C = int(S * 1.35)
    off = (C - S) // 2
    star = _starburst(S, 18, S * 0.5, S * 0.40, (255, 255, 255, 255))
    star.alpha_composite(_starburst(S, 18, S * 0.455, S * 0.365, accent + (255,)))
    star.alpha_composite(_starburst(S, 18, S * 0.40, S * 0.325, (255, 255, 255, 255)))
    sh = Image.new("RGBA", (C, C), (0, 0, 0, 0))
    sh.paste(Image.new("RGBA", star.size, (0, 0, 0, 115)), (off + 6, off + 12), star.getchannel("A"))
    img = Image.new("RGBA", (C, C), (0, 0, 0, 0))
    img.alpha_composite(sh.filter(ImageFilter.GaussianBlur(18)))
    img.alpha_composite(star, (off, off))
    img = img.rotate(-8, resample=Image.BICUBIC, expand=False)
    d = ImageDraw.Draw(img)
    cx = cy = C / 2
    price_c = top if sum(top) < 430 else (0x20, 0x24, 0x2b)
    nf = _font(40)
    pf, lines, ps = _fit_wrapped(d, price[:16], int(S * 0.62), 150, 98, 32, lh=1.0)
    gap_np, gap_ll = 16, 6

    # Über die echten Text-Begrenzungen exakt mittig stapeln
    def bbox(txt, font):
        return d.textbbox((0, 0), txt, font=font)  # (x0, y0, x1, y1)

    items = [("nur", nf, bbox("nur", nf))] + [(ln, pf, bbox(ln, pf)) for ln in lines]
    heights = [b[3] - b[1] for _, _, b in items]
    gaps = [gap_np] + [gap_ll] * (len(lines) - 1)
    total = sum(heights) + sum(gaps[:len(items) - 1])
    y = cy - total / 2
    for i, (txt, font, b) in enumerate(items):
        w = b[2] - b[0]
        col = (0x33, 0x33, 0x33) if txt == "nur" else price_c
        d.text((cx - w / 2 - b[0], y - b[1]), txt, font=font, fill=col)  # Padding herausrechnen
        y += (b[3] - b[1]) + (gaps[i] if i < len(gaps) else 0)
    return img


def _check(d, cx, cy, r, circle, tick):
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=circle)
    d.line([(cx - r * 0.42, cy + r * 0.02), (cx - r * 0.08, cy + r * 0.38), (cx + r * 0.46, cy - r * 0.40)],
           fill=tick, width=max(3, int(r * 0.26)), joint="curve")


def _draw_chips(content, feats, top, accent, y0):
    """Vertrags-Features als umbrechende Chips (zentriert) – füllt die freie Fläche.
    Gibt die Unterkante zurück."""
    from PIL import ImageDraw
    d = ImageDraw.Draw(content)
    f = _font(40)
    gap, ch = 18, 74
    maxw = W - 2 * M
    chipw = lambda tx: _text_w(d, tx, f) + 120
    rows, cur, curw = [], [], 0
    for tx in feats:
        w = chipw(tx)
        if cur and curw + gap + w > maxw:
            rows.append((cur, curw)); cur, curw = [], 0
        curw += (gap if cur else 0) + w
        cur.append((tx, w))
    if cur:
        rows.append((cur, curw))
    txt_c = top if sum(top) < 470 else (0x20, 0x24, 0x2b)
    y = y0
    for row, roww in rows:
        x = (W - roww) // 2
        for tx, w in row:
            _overlay_round(content, (x, y, x + w, y + ch), ch // 2, (255, 255, 255, 242))
            _check(d, x + 44, y + ch // 2, 22, accent, (255, 255, 255))
            d.text((x + 82, y + (ch - 40) // 2 - 3), tx, font=f, fill=txt_c)
            x += w + gap
        y += ch + 16
    return y


def _ctext(draw, s, font, y, fill, shadow=None):
    """Zentrierte Textzeile. Gibt die Textbreite zurück."""
    w = _text_w(draw, s, font)
    x = (W - w) // 2
    if shadow:
        draw.text((x + 2, y + 2), s, font=font, fill=shadow)
    draw.text((x, y), s, font=font, fill=fill)
    return w


def _ctext_wrapped(draw, s, box_w, y, cap, floor, fill, shadow=None, lh=1.08):
    """Zentrierter, umbrochener Textblock. Gibt die Unterkante y zurück."""
    f, lines, size = _fit_wrapped(draw, s, box_w, 400, cap, floor)
    for ln in lines:
        _ctext(draw, ln, f, y, fill, shadow)
        y += int(size * lh)
    return y


def _overlay_round(base, box, radius, fill, outline=None, ow=0):
    """Durchscheinendes (Frost-)Rechteck sauber auf base legen – via alpha_composite,
    damit die Deckkraft beim RGB-Export erhalten bleibt (direktes Zeichnen würde die
    Alpha der base-Pixel überschreiben und nach RGB-Flatten weiß werden)."""
    from PIL import Image, ImageDraw
    ov = Image.new("RGBA", base.size, (0, 0, 0, 0))
    ImageDraw.Draw(ov).rounded_rectangle(box, radius=radius, fill=fill, outline=outline, width=ow)
    base.alpha_composite(ov)


def _put_screenshot_card(base, screenshot, card, radius, border=None, bw=0):
    """Weiße, deckende Karte mit dem kompletten Screenshot (Kleingedrucktes bleibt lesbar)."""
    from PIL import Image, ImageDraw
    _rounded_shadow(base, card, radius, (255, 255, 255, 255))
    if border:
        ImageDraw.Draw(base).rounded_rectangle(card, radius=radius, outline=border + (255,), width=bw)
    pad = 28
    inner_w = (card[2] - card[0]) - 2 * pad
    inner_h = (card[3] - card[1]) - 2 * pad
    shot = _fit_resize(Image.open(screenshot).convert("RGB"), inner_w, inner_h)
    sx = card[0] + pad + (inner_w - shot.size[0]) // 2
    sy = card[1] + pad + (inner_h - shot.size[1]) // 2
    base.alpha_composite(_rounded_image(shot, 16), (sx, sy))


def _card_box(screenshot, top_min, bottom):
    """Kartenbox passend zum Seitenverhältnis des Screenshots (volle Breite, am unteren
    Rand verankert) – so bleibt keine große weiße Fläche übrig."""
    from PIL import Image
    iw, ih = Image.open(screenshot).size
    pad = 28
    disp_w = (W - 2 * M) - 2 * pad
    disp_h = disp_w * ih / iw
    maxh = bottom - top_min - 2 * pad
    if disp_h > maxh:                     # höhenbegrenzt -> Breite mitschrumpfen (keine weißen Ränder)
        disp_h = maxh
        disp_w = disp_h * iw / ih
    card_w, card_h = disp_w + 2 * pad, disp_h + 2 * pad
    x0 = (W - card_w) / 2
    y0 = top_min + ((bottom - top_min) - card_h) / 2   # mittig in der freien Fläche
    return (int(x0), int(y0), int(x0 + card_w), int(y0 + card_h))


def _period_band(content, draw, period, top, accent, dark, glass=False):
    pf = _font(44)
    ptxt = period.strip()[:80]
    size = 44
    for size in range(44, 23, -2):
        pf = _font(size)
        if _text_w(draw, ptxt, pf) <= W - 2 * M - 90:
            break
    tw = _text_w(draw, ptxt, pf)
    bh, by = 104, H - 206
    band = ((W - (tw + 104)) // 2, by, (W + (tw + 104)) // 2, by + bh)
    if glass:
        _overlay_round(content, band, 52, (255, 255, 255, 34), outline=accent + (210,), ow=2)
        tc = (255, 255, 255)
    else:
        _rounded_shadow(content, band, 52, (255, 255, 255, 244) if not dark else (26, 26, 26, 244), blur=20, dy=10)
        tc = top if not dark else (255, 255, 255)
    draw.text(((W - tw) // 2, by + (bh - size) // 2 - 4), ptxt, font=pf, fill=tc)


# Höhe der monatlichen Preis-Pille (inkl. Abstand danach) für die Layout-Messung
MONTHLY_H = 118


def _monthly_pill(content, draw, monthly, top, accent, glass, y):
    """Monatlicher Vertragspreis als auffällige, zentrierte Preis-Pille.
    Bold: weiße Pille mit „mtl."-Tag (Akzent) + großem Preis in Markenfarbe.
    Glas: dezente Glas-Pille. Gibt die neue Unterkante y zurück."""
    txt = monthly.strip()[:24]
    lf, pf = _font(34), _font(60)
    label = "mtl."
    lw, pw = _text_w(draw, label, lf), _text_w(draw, txt, pf)
    gap, pad, ph = 22, 40, 108
    tag_w = lw + 44
    total = pad + tag_w + gap + pw + pad
    x0 = (W - total) // 2
    box = (x0, y, x0 + total, y + ph)
    if glass:
        _overlay_round(content, box, ph // 2, (255, 255, 255, 30), outline=accent + (220,), ow=2)
        price_c, tag_fill, tag_tc = (255, 255, 255), accent + (255,), (255, 255, 255)
    else:
        _rounded_shadow(content, box, ph // 2, (255, 255, 255, 248), blur=22, dy=10)
        price_c = top if sum(top) < 430 else (0x20, 0x24, 0x2b)
        tag_fill, tag_tc = (accent + (255,)), (255, 255, 255)
        if sum(accent) > 600:                      # heller Akzent (z. B. congstar) -> dunkler Tag-Text
            tag_tc = (0x20, 0x24, 0x2b)
    tx = x0 + pad
    tag_box = (tx, y + (ph - 60) // 2, tx + tag_w, y + (ph + 60) // 2)
    _overlay_round(content, tag_box, 30, tag_fill)
    draw.text((tx + (tag_w - lw) // 2, y + (ph - 34) // 2 - 3), label, font=lf, fill=tag_tc)
    draw.text((tx + tag_w + gap, y + (ph - 60) // 2 - 6), txt, font=pf, fill=price_c)
    return y + ph


def _build_base(headline: str, period: str, carrier: str, phone_photo: Optional[Path],
                workdir: Path, style: str = "bold", price: str = "", features=None,
                tariff: str = "", smallprint: str = "", monthly: str = ""):
    """Baut die Ebenen für das Video: Hintergrund, Inhalt, Handy, Störer.
    Das Handy-PNG ist das zentrale Bild oben; alle wichtigen Infos stehen darunter
    (kein hineinkopierter Screenshot). Liefert (bg, content, phone|None, stoerer|None, (SX, SY))."""
    from PIL import Image, ImageDraw, ImageFilter

    feats = [f.strip() for f in (features or []) if f and f.strip()][:6]
    c = carrier.lower().strip()
    top, bot, txt, accent = BRANDS.get(c, BRANDS[""])
    label = LABELS.get(c, LABELS[""])
    glass = (style == "glass")
    content = Image.new("RGBA", (W, H), (0, 0, 0, 0))
    draw = ImageDraw.Draw(content)
    phone_png = stoerer_png = None
    SX = SY = 0

    if glass:
        bg = _gradient(_mix(top, (10, 12, 18), 0.55), (6, 7, 11), diag=0.22)
        glow = Image.new("RGBA", bg.size, (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse((W // 2 - 520, -260, W // 2 + 520, 620), fill=accent + (85,))
        bg.alpha_composite(glow.filter(ImageFilter.GaussianBlur(160)))
        head_c = (255, 255, 255)
        dark_txt = False
    else:
        dark_txt = (sum(txt) < 384)
        bg = _gradient(top, bot, diag=0.4)
        deco = Image.new("RGBA", bg.size, (0, 0, 0, 0))
        dd = ImageDraw.Draw(deco)
        dd.polygon([(0, 1240), (W, 1100), (W, 1320), (0, 1460)], fill=accent + (46,))
        dd.ellipse((-240, -300, 440, 380), fill=(255, 255, 255, 22))
        dd.ellipse((W - 160, 980, W + 320, 1520), fill=(255, 255, 255, 14))
        bg.alpha_composite(deco)
        head_c = txt

    # Kopf: ANGEBOT + Anbieter (links)
    pill_f = _font(34)
    pw_ = _text_w(draw, "ANGEBOT", pill_f)
    if glass:
        _overlay_round(content, (M, 78, M + pw_ + 56, 146), 34, (255, 255, 255, 38),
                       outline=(255, 255, 255, 90), ow=2)
        draw.text((M + 28, 93), "ANGEBOT", font=pill_f, fill=(255, 255, 255))
    else:
        _overlay_round(content, (M, 78, M + pw_ + 56, 146), 34,
                       (255, 255, 255, 244) if not dark_txt else (26, 26, 26, 244))
        draw.text((M + 28, 93), "ANGEBOT", font=pill_f, fill=(top if not dark_txt else (255, 255, 255)))
    draw.text((M + pw_ + 78, 90), label, font=_font(40), fill=(accent if glass else txt))

    # ----- Höhe der Infos UNTER dem Handy vorab messen, um das Handy passend zu skalieren -----
    avail_w = W - 2 * M
    hl_h = 0
    if headline.strip():
        _hf, _hlines, _hsize = _fit_wrapped(draw, headline.strip()[:70], avail_w, 400, 82, 44)
        hl_h = len(_hlines) * int(_hsize * 1.08) + 6
    tariff_h = 70 if tariff.strip() else 0
    monthly_h = MONTHLY_H if monthly.strip() else 0
    glass_price_h = 96 if (glass and price.strip()) else 0
    chips_h = 0
    if feats:
        _cf = _font(40)
        _gap, _ch = 18, 74
        _rows, _curw, _has = 0, 0, False
        for _tx in feats:
            _w = _text_w(draw, _tx, _cf) + 120
            if _has and _curw + _gap + _w > avail_w:
                _rows += 1; _curw = 0; _has = False
            _curw += (_gap if _has else 0) + _w; _has = True
        if _has:
            _rows += 1
        chips_h = _rows * (_ch + 16)
    sp_lines = 0
    if smallprint.strip():
        sp_lines = len(_wrap(draw, smallprint.strip()[:320], _font(24), avail_w - 40)[:4])
    ceiling = (H - 236 - sp_lines * 30) if sp_lines else (H - 206 - 24)
    content_need = hl_h + tariff_h + monthly_h + glass_price_h + 14 + chips_h

    # Handy-PNG: zentrales Bild oben (mittig) – Höhe so wählen, dass die Infos darunter passen
    PHONE_TOP = 140
    phone_box_h = 880
    if content_need:
        max_bottom = ceiling - 44 - content_need
        phone_box_h = int(max(470, min(880, max_bottom - PHONE_TOP)))
    ph_info = None
    if phone_photo:
        phone_png, ph_info = _place_phone((W, H), phone_photo, 720, phone_box_h, None, PHONE_TOP,
                                          shadow_alpha=(175 if glass else 150),
                                          blur=(46 if glass else 40), dx=12, dy=38)
    phone_bottom = (ph_info[1] + ph_info[3]) if ph_info else 300

    # Preis-Störer über die obere Ecke des Handys (klassischer Prospekt-Look)
    if price.strip() and not glass:
        st = _stoerer_image(price.strip(), top, accent, S=300)
        if ph_info:
            scx, scy = ph_info[0] + ph_info[2] - 30, ph_info[1] + 150
        else:
            scx, scy = W - 210, 330
        SX, SY = int(scx - st.size[0] / 2), int(scy - st.size[1] / 2)
        stoerer_png = st

    # ----- Infos UNTER dem Handy -----
    y = phone_bottom + 44
    if headline.strip():
        y = _ctext_wrapped(draw, headline.strip()[:70], W - 2 * M, y, 82, 44,
                           head_c, shadow=(None if glass else (0, 0, 0, 90)))
        y += 6
    if tariff.strip():
        _ctext(draw, tariff.strip()[:60], _font(44), y, accent if glass else head_c)
        y += 70
    if monthly.strip():
        y = _monthly_pill(content, draw, monthly, top, accent, glass, y) + 10
    if glass and price.strip():
        _ctext(draw, "nur " + price.strip()[:22], _font(66), y + 6, accent)
        y += 96
    y += 14
    chips_bottom = _draw_chips(content, feats, (255, 255, 255) if glass else top, accent, y) if feats else y

    # Kleingedrucktes (klein) über der Angebotsdauer
    if smallprint.strip():
        sf = _font(24)
        sp_c = (255, 255, 255, 165) if (glass or not dark_txt) else (20, 24, 30, 170)
        lines = _wrap(draw, smallprint.strip()[:320], sf, W - 2 * M - 40)[:4]
        sy = H - 236 - len(lines) * 30
        for ln in lines:
            _ctext(draw, ln, sf, sy, sp_c)
            sy += 30

    if period.strip():
        _period_band(content, draw, period, top, accent, dark_txt, glass=glass)

    bg_png = workdir / "bg.png"
    content_png = workdir / "content.png"
    bg.convert("RGB").save(bg_png)
    content.save(content_png)
    phone_file = stoerer_file = None
    if phone_png is not None:
        phone_file = workdir / "phone.png"
        phone_png.save(phone_file)
    if stoerer_png is not None:
        stoerer_file = workdir / "stoerer.png"
        stoerer_png.save(stoerer_file)
    return bg_png, content_png, phone_file, stoerer_file, (SX, SY)


def _sm(a, b):
    """ffmpeg-Ausdruck: weicher Übergang (smoothstep) zwischen a und b über die Zeit t."""
    u = f"clip((t-{a})/{b - a},0,1)"
    return f"({u}*{u}*(3-2*{u}))"


def make_offer_video(headline: str, period: str, out: Path, workdir: Path,
                     carrier: str = "", phone_photo: Optional[Path] = None,
                     style: str = "bold", price: str = "", features=None,
                     tariff: str = "", smallprint: str = "", monthly: str = ""):
    """Baut ein modernes 1080x1920-Video (15 s) mit sanften, gestaffelten Animationen:
    Infos blenden ein, das Handy-PNG (zentrales Bild oben) schwebt leicht, der Preis-Störer
    poppt mit dezenter Rotation. Markenfarben vollbild, wichtige Infos als Text/Chips darunter."""
    bg, content, phone, stoerer, (SX, SY) = _build_base(
        headline, period, carrier, phone_photo, workdir,
        style=style, price=price, features=features, tariff=tariff,
        smallprint=smallprint, monthly=monthly)

    inputs = ["-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(bg),
              "-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(content)]
    fc = ["[0:v]format=rgba[bg]",
          f"[1:v]format=rgba,fade=t=in:st=0:d=0.55:alpha=1[c]",
          f"[bg][c]overlay=x=0:y='(1-{_sm(0,0.55)})*24'[s1]"]
    cur, idx = "[s1]", 2
    if phone:
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(phone)]
        fc.append(f"[{idx}:v]format=rgba,fade=t=in:st=0.12:d=0.5:alpha=1[p]")
        fc.append(f"{cur}[p]overlay=x='(1-{_sm(0.12,0.9)})*460':y='7*sin(2*PI*t/3.2)'[s2]")
        cur = "[s2]"; idx += 1
    if stoerer:
        inputs += ["-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(stoerer)]
        fc.append(f"[{idx}:v]rotate='(3*sin(2*PI*t/3.2))*PI/180':c=none:ow=iw:oh=ih,"
                  f"fade=t=in:st=0.55:d=0.4:alpha=1[st]")
        fc.append(f"{cur}[st]overlay=x={SX}:y='{SY}+(1-{_sm(0.55,1.0)})*(0-22)'[s3]")
        cur = "[s3]"; idx += 1
    inputs += ["-f", "lavfi", "-t", str(DUR), "-i", "anullsrc=r=48000:cl=stereo"]
    amap = f"{idx}:a"
    fc.append(f"{cur}fade=t=out:st={DUR - 0.5}:d=0.5,format=yuv420p[v]")

    (workdir / "filter.txt").write_text(";\n".join(fc))
    args = (["ffmpeg", "-y", "-hide_banner", "-loglevel", "error"] + inputs +
            ["-filter_complex_script", str(workdir / "filter.txt"),
             "-map", "[v]", "-map", amap, "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-r", str(FPS), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
             "-movflags", "+faststart", "-t", str(DUR), str(out)])
    res = subprocess.run(args, capture_output=True, text=True, timeout=300)
    if res.returncode != 0 or not out.exists():
        raise HTTPException(500, "Video konnte nicht erstellt werden: "
                            + (res.stderr.strip().splitlines() or ["?"])[-1][:200])


def make_offers_router(data_dir: Path, require_admin: Callable, register_media: Callable,
                       add_to_playlists: Callable, delete_media: Callable):
    root = data_dir / "offers"
    wdir, indir = root / "work", root / "in"
    for d in (root, wdir, indir):
        d.mkdir(parents=True, exist_ok=True)
    reg_file = root / "offers.json"
    lock = threading.Lock()
    r = APIRouter()

    def load_reg() -> list:
        try:
            return json.loads(reg_file.read_text())
        except (OSError, ValueError):
            return []

    def save_reg(items: list):
        tmp = root / "offers.tmp"
        tmp.write_text(json.dumps(items))
        tmp.replace(reg_file)

    def _expired(valid_until: str) -> bool:
        if not valid_until:
            return False
        try:
            return date.today() > datetime.strptime(valid_until, "%Y-%m-%d").date()
        except ValueError:
            return False

    def purge_expired() -> int:
        """Abgelaufene Angebote (Video + Eintrag) entfernen. Gibt die Anzahl zurück."""
        removed = 0
        with lock:
            items = load_reg()
            keep = []
            for it in items:
                if _expired(it.get("valid_until", "")):
                    try:
                        delete_media(it["media_id"])
                    except Exception:  # noqa: BLE001 – Medium evtl. schon weg
                        pass
                    removed += 1
                else:
                    keep.append(it)
            if removed:
                save_reg(keep)
        return removed

    # ---------------------------------------------------------------- Endpunkte
    @r.get("/api/admin/offers", dependencies=[Depends(require_admin)])
    def list_offers():
        items = load_reg()
        out = []
        for it in items:
            out.append({**it, "expired": _expired(it.get("valid_until", ""))})
        return sorted(out, key=lambda x: x.get("created", 0), reverse=True)

    @r.post("/api/admin/offers", dependencies=[Depends(require_admin)])
    def create_offer(phone: Optional[UploadFile] = File(None), headline: str = Form(""),
                     period: str = Form(""),
                     valid_until: str = Form(""), playlist_ids: str = Form("[]"),
                     carrier: str = Form(""), style: str = Form("bold"), price: str = Form(""),
                     features: str = Form(""), tariff: str = Form(""), smallprint: str = Form(""),
                     monthly: str = Form("")):
        has_phone = bool(phone and phone.filename)
        pext = Path(phone.filename or "").suffix.lower() if has_phone else ""
        if has_phone and pext not in IMG_EXT:
            raise HTTPException(400, "Bitte ein Handy-Foto als Bild hochladen (am besten ein "
                                     "freigestelltes PNG mit transparentem Hintergrund)")
        if valid_until and _expired(valid_until):
            raise HTTPException(400, "Das Anzeigen-bis-Datum liegt in der Vergangenheit")
        try:
            pids = [int(x) for x in json.loads(playlist_ids or "[]")][:20]
        except (ValueError, TypeError):
            pids = []
        phone_path = None
        if has_phone:
            phone_path = indir / (uuid.uuid4().hex + pext)
            with open(phone_path, "wb") as o:
                while chunk := phone.file.read(1024 * 1024):
                    o.write(chunk)
        work = wdir / uuid.uuid4().hex
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            out = work / "offer.mp4"
            feat_list = [l.strip() for l in (features or "").splitlines() if l.strip()][:6]
            phone_src = phone_path if phone_path else (DEFAULT_PHONE if DEFAULT_PHONE.exists() else None)
            make_offer_video(headline, period, out, work,
                             carrier=carrier, phone_photo=phone_src,
                             style=(style or "bold"), price=price, features=feat_list,
                             tariff=tariff, smallprint=smallprint, monthly=monthly)
            title = (headline.strip() or "Angebot") + (f" – {period.strip()}" if period.strip() else "")
            m = register_media(out, f"{title[:110]}.mp4", "video/mp4", title[:110])
        finally:
            shutil.rmtree(work, ignore_errors=True)
            if phone_path:
                phone_path.unlink(missing_ok=True)
        if pids:
            add_to_playlists(m["id"], pids)
        rec = {"id": uuid.uuid4().hex, "media_id": m["id"], "headline": headline.strip()[:80],
               "period": period.strip()[:90], "valid_until": valid_until or "", "playlist_ids": pids,
               "carrier": carrier.lower().strip(), "style": (style or "bold"),
               "price": price.strip()[:22], "features": feat_list, "tariff": tariff.strip()[:60],
               "monthly": monthly.strip()[:24],
               "smallprint": smallprint.strip()[:320], "created": time.time()}
        with lock:
            save_reg([rec] + load_reg())
        return {**rec, "expired": False, "title": m["title"]}

    @r.delete("/api/admin/offers/{offer_id}", dependencies=[Depends(require_admin)])
    def delete_offer(offer_id: str):
        with lock:
            items = load_reg()
            hit = next((x for x in items if x["id"] == offer_id), None)
            if not hit:
                raise HTTPException(404, "Angebot nicht gefunden")
            try:
                delete_media(hit["media_id"])
            except Exception:  # noqa: BLE001
                pass
            save_reg([x for x in items if x["id"] != offer_id])
        return {"ok": True}

    # ---------------------------------------------------------------- Hintergrund: Abgelaufene löschen
    def _loop():
        while True:
            try:
                purge_expired()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(3600)

    threading.Thread(target=_loop, daemon=True).start()
    return r
