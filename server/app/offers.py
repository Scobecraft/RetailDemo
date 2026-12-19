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
IMG_EXT = {".png", ".jpg", ".jpeg", ".webp", ".bmp", ".gif", ".heic"}
DUR = 15          # Sekunden je Angebot
FPS = 30
W, H = 1080, 1920  # Hochkant
ORANGE = "0xee7f00"
BG = "0x121419"


def _fit_fontsize(text: str, box_w: int, cap: int, floor: int) -> int:
    """Schriftgröße so wählen, dass der Text in die Breite passt.

    DejaVuSans-Bold ist breit: ein Zeichen ist im Schnitt ~0,62 * Schriftgröße breit.
    """
    if not text:
        return cap
    return max(floor, min(cap, int(box_w / (len(text) * 0.62))))


def make_offer_video(screenshot: Path, headline: str, period: str, out: Path, workdir: Path):
    """Baut aus dem Screenshot ein 1080x1920-Video (15 s) mit einheitlichem Rahmen + Animation."""
    has_title = bool(headline.strip())
    # Platz oben für die Überschrift nur, wenn es eine gibt
    img_top = 230 if has_title else 150
    img_h = 1430 if has_title else 1510
    fc = []
    fc.append(f"color=c={BG}:s={W}x{H}:r={FPS}:d={DUR}[bg]")
    # Screenshot vollständig einpassen (contain) + weißer Rahmen – nichts wird abgeschnitten
    fc.append(f"[0:v]scale=1000:{img_h}:force_original_aspect_ratio=decrease:flags=lanczos,setsar=1,"
              f"pad=iw+16:ih+16:8:8:color=white[img]")
    fc.append(f"[bg][img]overlay=x=(W-w)/2:y='{img_top}+({img_h}-h)/2'[c0]")
    # oranger Balken fährt oben von links ein
    fc.append(f"color=c={ORANGE}:s={W}x12:d={DUR}[tb]")
    fc.append(f"[c0][tb]overlay=x='min(0,-{W}+{W}*min(1,t/0.6))':y=0[c1]")
    cur = "[c1]"
    tdir = workdir
    if has_title:
        tf = tdir / "headline.txt"
        tf.write_text(headline.strip()[:80], encoding="utf-8")
        fs = _fit_fontsize(headline.strip()[:80], 980, 70, 30)
        fc.append(f"{cur}drawtext=fontfile='{FONT_BOLD}':textfile='{tf}':expansion=none:fontsize={fs}:"
                  f"fontcolor=white:x=(w-text_w)/2:y='120-20*(1-min(1,t/0.5))':"
                  f"alpha='min(1,t/0.5)':shadowcolor=black@0.5:shadowx=2:shadowy=2[ct]")
        cur = "[ct]"
    if period.strip():
        pf = tdir / "period.txt"
        pf.write_text(period.strip()[:90], encoding="utf-8")
        pfs = _fit_fontsize(period.strip()[:90], 840, 46, 20)
        band_y, band_h = H - 210, 120
        fc.append(f"{cur}drawbox=x=90:y={band_y}:w=900:h={band_h}:color={ORANGE}@0.96:t=fill[cb]")
        fc.append(f"[cb]drawtext=fontfile='{FONT_BOLD}':textfile='{pf}':expansion=none:fontsize={pfs}:"
                  f"fontcolor={BG}:x=(w-text_w)/2:y='{band_y}+({band_h}-text_h)/2':"
                  f"alpha='min(1,max(0,(t-0.3)/0.5))'[cp]")
        cur = "[cp]"
    fc.append(f"{cur}fade=t=in:st=0:d=0.5,fade=t=out:st={DUR - 0.5}:d=0.5,format=yuv420p[v]")
    (workdir / "filter.txt").write_text(";\n".join(fc))
    args = ["ffmpeg", "-y", "-hide_banner", "-loglevel", "error",
            "-loop", "1", "-framerate", str(FPS), "-t", str(DUR), "-i", str(screenshot),
            "-f", "lavfi", "-t", str(DUR), "-i", "anullsrc=r=48000:cl=stereo",
            "-filter_complex_script", str(workdir / "filter.txt"),
            "-map", "[v]", "-map", "1:a", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
            "-r", str(FPS), "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "96k",
            "-movflags", "+faststart", "-t", str(DUR), str(out)]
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
                     valid_until: str = Form(""), playlist_ids: str = Form("[]")):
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
        work = wdir / uuid.uuid4().hex
        shutil.rmtree(work, ignore_errors=True)
        work.mkdir(parents=True)
        try:
            out = work / "offer.mp4"
            make_offer_video(shot, headline, period, out, work)
            title = (headline.strip() or "Angebot") + (f" – {period.strip()}" if period.strip() else "")
            m = register_media(out, f"{title[:110]}.mp4", "video/mp4", title[:110])
        finally:
            shutil.rmtree(work, ignore_errors=True)
            shot.unlink(missing_ok=True)
        if pids:
            add_to_playlists(m["id"], pids)
        rec = {"id": uuid.uuid4().hex, "media_id": m["id"], "headline": headline.strip()[:80],
               "period": period.strip()[:90], "valid_until": valid_until or "", "playlist_ids": pids,
               "created": time.time()}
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
