"""Reiter „Angebote": Screenshot eines Angebots hochladen -> einheitliches Hochkant-Video.

Der Screenshot wird vollständig und lesbar gezeigt (das Kleingedruckte bleibt erhalten, es wird
nichts weggeschnitten). Oben eine optionale Überschrift, unten die Angebotsdauer. Das fertige Video
kommt in die gewählte(n) Playlist(s). Zu jedem Angebot wird ein „Anzeigen bis"-Datum gespeichert –
ist es abgelaufen, löscht der Server Video + Eintrag automatisch wieder.
"""
import json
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


def _build_base(screenshot: Path, headline: str, period: str, carrier: str,
                phone_photo: Optional[Path], workdir: Path):
    """Komplettes Standbild (ohne Handy-Animationsversatz) als PNG bauen. Liefert (base_png, phone_png|None)."""
    import numpy as np
    from PIL import Image, ImageDraw, ImageFilter

    c = carrier.lower().strip()
    top, bot, txt, accent = BRANDS.get(c, BRANDS[""])
    label = LABELS.get(c, LABELS[""])
    dark_txt = (sum(txt) < 384)  # helle Markenfarbe -> dunkler Text

    # 1) Diagonaler Markenverlauf (vollbild) via numpy
    yy = np.linspace(0, 1, H)[:, None]
    xx = np.linspace(0, 0.35, W)[None, :]
    t = np.clip(yy + xx, 0, 1)
    grad = np.empty((H, W, 3), np.uint8)
    for i in range(3):
        grad[..., i] = (top[i] * (1 - t) + bot[i] * t).astype(np.uint8)
    base = Image.fromarray(grad, "RGB").convert("RGBA")

    # 2) Dekorative, transparente Lichtkreise
    deco = Image.new("RGBA", base.size, (0, 0, 0, 0))
    dd = ImageDraw.Draw(deco)
    glow = (255, 255, 255, 30) if not dark_txt else (255, 255, 255, 60)
    dd.ellipse((-260, -320, 520, 460), fill=glow)
    dd.ellipse((W - 360, H - 520, W + 320, H + 120), fill=(0, 0, 0, 40))
    base.alpha_composite(deco.filter(ImageFilter.GaussianBlur(60)))

    draw = ImageDraw.Draw(base)
    M = 70  # Seitenrand

    # 3) Kopf: „ANGEBOT"-Pill + Anbietername
    pill_f = _font(34)
    pill_txt = "ANGEBOT"
    pw = _text_w(draw, pill_txt, pill_f)
    pill_box = (M, 84, M + pw + 64, 84 + 70)
    pill_fill = (255, 255, 255, 235) if not dark_txt else (26, 26, 26, 235)
    pill_tc = (top if not dark_txt else (255, 255, 255))
    draw.rounded_rectangle(pill_box, radius=35, fill=pill_fill)
    draw.text((M + 32, 84 + 16), pill_txt, font=pill_f, fill=pill_tc)
    lf = _font(40)
    draw.text((pill_box[2] + 24, 84 + 14), label, font=lf, fill=txt)

    # 4) Überschrift (umbrochen) – Platz je nach Handybild
    head_top = 190
    head_right = (W - 420) if phone_photo else (W - M)
    head_bottom = 540
    if headline.strip():
        hf, lines, hs = _fit_wrapped(draw, headline.strip()[:90], head_right - M,
                                     head_bottom - head_top, 92, 40)
        y = head_top
        for ln in lines:
            draw.text((M + 2, y + 2), ln, font=hf, fill=(0, 0, 0, 90))  # weicher Schatten
            draw.text((M, y), ln, font=hf, fill=txt)
            y += int(hs * 1.12)

    # 5) Handy-Foto als freigestelltes Hero-Element (optional) -> eigene Ebene für Slide-in
    phone_png = None
    if phone_photo:
        try:
            ph = Image.open(phone_photo)
            ph = Image.open(phone_photo).convert("RGBA") if ph.mode != "RGBA" else ph
        except Exception:
            ph = None
        if ph is not None:
            box_w, box_h = 360, 560
            ph.thumbnail((box_w, box_h), Image.LANCZOS)
            px = W - M - ph.size[0]
            py = 150
            layer = Image.new("RGBA", base.size, (0, 0, 0, 0))
            sh = Image.new("RGBA", base.size, (0, 0, 0, 0))
            ImageDraw.Draw(sh).rounded_rectangle(
                (px - 6, py + 22, px + ph.size[0] + 6, py + ph.size[1] + 22),
                radius=40, fill=(0, 0, 0, 120))
            layer.alpha_composite(sh.filter(ImageFilter.GaussianBlur(30)))
            layer.alpha_composite(_rounded_image(ph, 36), (px, py))
            phone_png = layer

    # 6) Große weiße Karte mit dem Screenshot (Kleingedrucktes bleibt lesbar)
    card_top = 600 if (headline.strip() or phone_photo) else 300
    card = (M - 10, card_top, W - M + 10, H - 250)
    _rounded_shadow(base, card, 44, (255, 255, 255, 255))
    pad = 30
    inner_w = (card[2] - card[0]) - 2 * pad
    inner_h = (card[3] - card[1]) - 2 * pad
    shot = Image.open(screenshot).convert("RGB")
    shot.thumbnail((inner_w, inner_h), Image.LANCZOS)
    sx = card[0] + pad + (inner_w - shot.size[0]) // 2
    sy = card[1] + pad + (inner_h - shot.size[1]) // 2
    base.alpha_composite(_rounded_image(shot, 18), (sx, sy))

    # 7) Angebotsdauer-Pill unten
    if period.strip():
        pf = _font(44)
        ptxt = period.strip()[:80]
        # bei Bedarf verkleinern, damit es in die Breite passt
        for size in range(44, 23, -2):
            pf = _font(size)
            if _text_w(draw, ptxt, pf) <= W - 2 * M - 80:
                break
        tw = _text_w(draw, ptxt, pf)
        bh = 108
        by = H - 220
        bx0 = (W - (tw + 96)) // 2
        band = (bx0, by, bx0 + tw + 96, by + bh)
        pill_fill = (255, 255, 255, 240) if not dark_txt else (26, 26, 26, 240)
        pill_tc = (top if not dark_txt else (255, 255, 255))
        _rounded_shadow(base, band, 54, pill_fill, blur=20, dy=10)
        draw.text(((W - tw) // 2, by + (bh - size) // 2 - 4), ptxt, font=pf, fill=pill_tc)

    base_png = workdir / "base.png"
    base.convert("RGB").save(base_png)
    phone_file = None
    if phone_png is not None:
        phone_file = workdir / "phone.png"
        phone_png.save(phone_file)
    return base_png, phone_file


def make_offer_video(screenshot: Path, headline: str, period: str, out: Path, workdir: Path,
                     carrier: str = "", phone_photo: Optional[Path] = None):
    """Baut aus dem Screenshot ein modernes 1080x1920-Video (15 s): Markenverlauf vollbild,
    optionales Handy-Foto, weiße Karte mit dem kompletten Screenshot, Angebotsdauer unten."""
    base_png, phone_png = _build_base(screenshot, headline, period, carrier, phone_photo, workdir)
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
                     carrier: str = Form(""), phone: Optional[UploadFile] = File(None)):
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
                             carrier=carrier, phone_photo=phone_path)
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
               "carrier": carrier.lower().strip(), "created": time.time()}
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
