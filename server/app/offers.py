"""Reiter „Angebote": Screenshot eines Angebots hochladen -> einheitliches Hochkant-Video.

Der Screenshot wird vollständig und lesbar gezeigt (das Kleingedruckte bleibt erhalten, es wird
nichts weggeschnitten). Oben eine optionale Überschrift, unten die Angebotsdauer. Das fertige Video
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
DUR = 15          # Sekunden je Angebot
FPS = 30
W, H = 1080, 1920  # Hochkant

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


def _place_phone(base_size, phone_path, box_w, box_h, final_x, final_y,
                 shadow_alpha=150, blur=36, dx=18, dy=34):
    """Freigestelltes Handy-PNG (Transparenz bleibt erhalten) mit Silhouetten-Schatten
    auf eine eigene, volle Leinwand legen – für die Slide-in-Animation."""
    from PIL import Image, ImageFilter
    try:
        ph = Image.open(phone_path).convert("RGBA")
    except Exception:
        return None, None
    ph.thumbnail((box_w, box_h), Image.LANCZOS)
    a = ph.getchannel("A")
    if a.getextrema()[0] >= 250:      # kein transparenter Hintergrund -> Ecken abrunden
        ph = _rounded_image(ph, 40)
        a = ph.getchannel("A")
    fx = (final_x if final_x is not None else 0)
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


def _price_stoerer(base, cx, cy, price, top, accent, S=420):
    """Zacken-Störer mit Preis – klassischer Werbeprospekt-Look."""
    from PIL import Image, ImageDraw, ImageFilter
    star = _starburst(S, 18, S * 0.5, S * 0.40, (255, 255, 255, 255))
    star.alpha_composite(_starburst(S, 18, S * 0.455, S * 0.365, accent + (255,)))
    star.alpha_composite(_starburst(S, 18, S * 0.40, S * 0.325, (255, 255, 255, 255)))
    star = star.rotate(-9, resample=Image.BICUBIC, expand=False)
    sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
    sh.paste(Image.new("RGBA", star.size, (0, 0, 0, 120)),
             (int(cx - S / 2) + 8, int(cy - S / 2) + 14), star.getchannel("A"))
    base.alpha_composite(sh.filter(ImageFilter.GaussianBlur(22)))
    base.alpha_composite(star, (int(cx - S / 2), int(cy - S / 2)))
    d = ImageDraw.Draw(base)
    price_c = top if sum(top) < 430 else (0x20, 0x24, 0x2b)
    nf = _font(42)
    nw = _text_w(d, "nur", nf)
    d.text((cx - nw / 2, cy - 104), "nur", font=nf, fill=(0x33, 0x33, 0x33))
    pf, lines, ps = _fit_wrapped(d, price[:18], int(S * 0.64), 170, 104, 34, lh=1.0)
    y = cy - 54
    for ln in lines:
        w = _text_w(d, ln, pf)
        d.text((cx - w / 2, y), ln, font=pf, fill=price_c)
        y += int(ps * 1.02)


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
    shot = Image.open(screenshot).convert("RGB")
    shot.thumbnail((inner_w, inner_h), Image.LANCZOS)
    sx = card[0] + pad + (inner_w - shot.size[0]) // 2
    sy = card[1] + pad + (inner_h - shot.size[1]) // 2
    base.alpha_composite(_rounded_image(shot, 16), (sx, sy))


def _build_base(screenshot: Path, headline: str, period: str, carrier: str,
                phone_photo: Optional[Path], workdir: Path, style: str = "bold", price: str = ""):
    """Komplettes Standbild (ohne Handy-Animationsversatz) als PNG bauen. Liefert (base_png, phone_png|None)."""
    from PIL import Image, ImageDraw, ImageFilter

    c = carrier.lower().strip()
    top, bot, txt, accent = BRANDS.get(c, BRANDS[""])
    label = LABELS.get(c, LABELS[""])
    M = 64
    phone_png = None

    if style == "glass":
        # ---------- Elegant / Dark Glass ----------
        base = _gradient(_mix(top, (10, 12, 18), 0.55), (6, 7, 11), diag=0.22)
        glow = Image.new("RGBA", base.size, (0, 0, 0, 0))
        gd = ImageDraw.Draw(glow)
        gd.ellipse((W - 560, -220, W + 320, 560), fill=accent + (90,))
        gd.ellipse((-320, 760, 420, 1500), fill=_mix(top, (255, 255, 255), 0.2) + (60,))
        base.alpha_composite(glow.filter(ImageFilter.GaussianBlur(150)))
        draw = ImageDraw.Draw(base)

        # Kopf: feine Frost-Chip + Anbieter
        chip_f = _font(30)
        ct = "ANGEBOT"
        cw = _text_w(draw, ct, chip_f)
        chip = (M, 80, M + cw + 56, 80 + 60)
        _overlay_round(base, chip, 30, (255, 255, 255, 38), outline=(255, 255, 255, 90), ow=2)
        draw.text((M + 28, 80 + 14), ct, font=chip_f, fill=(255, 255, 255))
        draw.text((chip[2] + 22, 80 + 10), label, font=_font(38), fill=accent)

        # Handy rechts
        ph_info = None
        if phone_photo:
            pw, phh = 450, 820
            fx = W - 30 - pw
            phone_png, ph_info = _place_phone(base.size, phone_photo, pw, phh, fx, 140,
                                              shadow_alpha=175, blur=46, dx=10, dy=42)

        # Überschrift links
        head_right = (ph_info[0] - 24) if ph_info else (W - M)
        if headline.strip():
            hf, lines, hs = _fit_wrapped(draw, headline.strip()[:90], head_right - M, 430, 88, 40)
            y = 210
            for ln in lines:
                draw.text((M, y), ln, font=hf, fill=(255, 255, 255))
                y += int(hs * 1.1)
            if price.strip():
                draw.text((M, y + 14), "nur", font=_font(36), fill=(210, 214, 222))
                draw.text((M, y + 54), price.strip()[:22], font=_font(78), fill=accent)

        # Glas-Karte mit Screenshot
        card_top = 980 if (headline.strip() or phone_photo) else 360
        card = (M, card_top, W - M, H - 250)
        _put_screenshot_card(base, screenshot, card, 40, border=accent, bw=3)

        # Angebotsdauer: Frost-Pill
        if period.strip():
            pf = _font(42)
            ptxt = period.strip()[:80]
            for size in range(42, 23, -2):
                pf = _font(size)
                if _text_w(draw, ptxt, pf) <= W - 2 * M - 90:
                    break
            tw = _text_w(draw, ptxt, pf)
            bh, by = 104, H - 216
            band = ((W - (tw + 110)) // 2, by, (W + (tw + 110)) // 2, by + bh)
            _overlay_round(base, band, 52, (255, 255, 255, 34), outline=accent + (210,), ow=2)
            draw.text(((W - tw) // 2, by + (bh - size) // 2 - 4), ptxt, font=pf, fill=(255, 255, 255))

    else:
        # ---------- Bold / Prospekt ----------
        dark_txt = (sum(txt) < 384)
        base = _gradient(top, bot, diag=0.4)
        deco = Image.new("RGBA", base.size, (0, 0, 0, 0))
        dd = ImageDraw.Draw(deco)
        dd.polygon([(0, 1120), (W, 980), (W, 1200), (0, 1340)], fill=accent + (46,))
        dd.ellipse((-220, -280, 440, 380), fill=(255, 255, 255, 26))
        dd.ellipse((W - 220, 300, W + 260, 860), fill=(255, 255, 255, 16))
        base.alpha_composite(deco)
        draw = ImageDraw.Draw(base)

        # Kopf
        pill_f = _font(34)
        pw_ = _text_w(draw, "ANGEBOT", pill_f)
        pill = (M, 80, M + pw_ + 60, 80 + 68)
        pill_fill = (255, 255, 255, 240) if not dark_txt else (26, 26, 26, 240)
        draw.rounded_rectangle(pill, radius=34, fill=pill_fill)
        draw.text((M + 30, 80 + 15), "ANGEBOT", font=pill_f, fill=(top if not dark_txt else (255, 255, 255)))
        draw.text((pill[2] + 22, 80 + 12), label, font=_font(40), fill=txt)

        # Handy rechts (groß)
        ph_info = None
        if phone_photo:
            pw, phh = 480, 880
            fx = W - 24 - pw
            phone_png, ph_info = _place_phone(base.size, phone_photo, pw, phh, fx, 130,
                                              shadow_alpha=150, blur=38, dx=18, dy=34)

        # Überschrift links
        head_right = (ph_info[0] - 20) if ph_info else (W - M)
        if headline.strip():
            hf, lines, hs = _fit_wrapped(draw, headline.strip()[:90], head_right - M, 470, 96, 42)
            y = 200
            for ln in lines:
                draw.text((M + 3, y + 3), ln, font=hf, fill=(0, 0, 0, 90))
                draw.text((M, y), ln, font=hf, fill=txt)
                y += int(hs * 1.1)

        # Karte mit Screenshot
        card_top = 820 if (headline.strip() or phone_photo) else 320
        card = (M - 6, card_top, W - M + 6, H - 250)
        _put_screenshot_card(base, screenshot, card, 44)

        # Preis-Störer (sitzt in der Lücke links über der oberen Kartenkante)
        if price.strip():
            _price_stoerer(base, 205, card_top - 48, price.strip(), top, accent)

        # Angebotsdauer-Band unten
        if period.strip():
            pf = _font(44)
            ptxt = period.strip()[:80]
            for size in range(44, 23, -2):
                pf = _font(size)
                if _text_w(draw, ptxt, pf) <= W - 2 * M - 80:
                    break
            tw = _text_w(draw, ptxt, pf)
            bh, by = 108, H - 216
            band = ((W - (tw + 96)) // 2, by, (W + (tw + 96)) // 2, by + bh)
            pill_fill = (255, 255, 255, 242) if not dark_txt else (26, 26, 26, 242)
            _rounded_shadow(base, band, 54, pill_fill, blur=20, dy=10)
            draw.text(((W - tw) // 2, by + (bh - size) // 2 - 4), ptxt, font=pf,
                      fill=(top if not dark_txt else (255, 255, 255)))

    base_png = workdir / "base.png"
    base.convert("RGB").save(base_png)
    phone_file = None
    if phone_png is not None:
        phone_file = workdir / "phone.png"
        phone_png.save(phone_file)
    return base_png, phone_file


def make_offer_video(screenshot: Path, headline: str, period: str, out: Path, workdir: Path,
                     carrier: str = "", phone_photo: Optional[Path] = None,
                     style: str = "bold", price: str = ""):
    """Baut aus dem Screenshot ein modernes 1080x1920-Video (15 s): Markenfarben vollbild,
    freigestelltes Handy-Foto, Karte mit dem kompletten Screenshot, Angebotsdauer unten."""
    base_png, phone_png = _build_base(screenshot, headline, period, carrier, phone_photo,
                                      workdir, style=style, price=price)
    fc = []
    if phone_png:
        # Handy fährt in den ersten 0,6 s von rechts ein
        fc.append(f"[0:v]format=rgba[bg]")
        fc.append(f"[1:v]format=rgba[ph]")
        fc.append(f"[bg][ph]overlay=x='(1-min(1,t/0.6))*340':y=0:format=auto[cv]")
        fc.append(f"[cv]fade=t=in:st=0:d=0.5,fade=t=out:st={DUR - 0.5}:d=0.5,format=yuv420p[v]")
        inputs = ["-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(base_png),
                  "-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(phone_png),
                  "-f", "lavfi", "-t", str(DUR), "-i", "anullsrc=r=48000:cl=stereo"]
        amap = "2:a"
    else:
        fc.append(f"[0:v]fade=t=in:st=0:d=0.5,fade=t=out:st={DUR - 0.5}:d=0.5,format=yuv420p[v]")
        inputs = ["-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(base_png),
                  "-f", "lavfi", "-t", str(DUR), "-i", "anullsrc=r=48000:cl=stereo"]
        amap = "1:a"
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
    def create_offer(file: UploadFile = File(...), headline: str = Form(""), period: str = Form(""),
                     valid_until: str = Form(""), playlist_ids: str = Form("[]"),
                     carrier: str = Form(""), style: str = Form("bold"), price: str = Form(""),
                     phone: Optional[UploadFile] = File(None)):
        ext = Path(file.filename or "").suffix.lower()
        if ext not in IMG_EXT:
            raise HTTPException(400, "Bitte einen Screenshot als Bild (PNG, JPG, WEBP) hochladen")
        if valid_until and _expired(valid_until):
            raise HTTPException(400, "Das Anzeigen-bis-Datum liegt in der Vergangenheit")
        try:
            pids = [int(x) for x in json.loads(playlist_ids or "[]")][:20]
        except (ValueError, TypeError):
            pids = []
        shot = indir / (uuid.uuid4().hex + ext)
        with open(shot, "wb") as o:
            while chunk := file.file.read(1024 * 1024):
                o.write(chunk)
        phone_path = None
        if phone is not None and phone.filename:
            pext = Path(phone.filename).suffix.lower()
            if pext in IMG_EXT:
                phone_path = indir / (uuid.uuid4().hex + pext)
                with open(phone_path, "wb") as o:
                    while chunk := phone.file.read(1024 * 1024):
                        o.write(chunk)
        work = wdir / uuid.uuid4().hex
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            out = work / "offer.mp4"
            make_offer_video(shot, headline, period, out, work,
                             carrier=carrier, phone_photo=phone_path,
                             style=(style or "bold"), price=price)
            title = (headline.strip() or "Angebot") + (f" – {period.strip()}" if period.strip() else "")
            m = register_media(out, f"{title[:110]}.mp4", "video/mp4", title[:110])
        finally:
            shutil.rmtree(work, ignore_errors=True)
            shot.unlink(missing_ok=True)
            if phone_path:
                phone_path.unlink(missing_ok=True)
        if pids:
            add_to_playlists(m["id"], pids)
        rec = {"id": uuid.uuid4().hex, "media_id": m["id"], "headline": headline.strip()[:80],
               "period": period.strip()[:90], "valid_until": valid_until or "", "playlist_ids": pids,
               "carrier": carrier.lower().strip(), "style": (style or "bold"),
               "price": price.strip()[:22], "created": time.time()}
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
