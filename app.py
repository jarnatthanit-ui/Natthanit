import base64
import hashlib
import hmac
import os
import re
import time
import uuid
from datetime import datetime, timezone, timedelta
from pathlib import Path
from typing import Dict, List, Tuple

import httpx
from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from PIL import Image, ImageDraw, ImageFont

# ==============================================================================
# Configuration (Set in Render / Cloud Run Environment Variables)
# ==============================================================================
LINE_CHANNEL_SECRET = os.getenv("LINE_CHANNEL_SECRET", "").strip()
LINE_CHANNEL_ACCESS_TOKEN = os.getenv("LINE_CHANNEL_ACCESS_TOKEN", "").strip()
PUBLIC_BASE_URL = os.getenv("PUBLIC_BASE_URL", "").rstrip("/")  # e.g. https://your-bot.onrender.com

BASE_DIR = Path(__file__).resolve().parent
TEMPLATES_DIR = BASE_DIR / "templates"
FONTS_DIR = BASE_DIR / "fonts"
PDF_CACHE_DIR = Path(os.getenv("PDF_CACHE_DIR", "/tmp/cso_pdfs"))
PDF_CACHE_DIR.mkdir(parents=True, exist_ok=True)

FONT_TH_REG = str(FONTS_DIR / "NotoLoopedThai-Regular.ttf")
FONT_TH_BOLD = str(FONTS_DIR / "NotoLoopedThai-Bold.ttf")
FONT_EN_REG = str(FONTS_DIR / "NotoSans-Regular.ttf")
FONT_EN_BOLD = str(FONTS_DIR / "NotoSans-Bold.ttf")

THAI_COMBINING = set("\u0e31\u0e34\u0e35\u0e36\u0e37\u0e38\u0e39\u0e3a\u0e47\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4d\u0e4e")
UPPER_VOWELS = set("\u0e31\u0e34\u0e35\u0e36\u0e37\u0e47\u0e4d")
TONE_MARKS = set("\u0e48\u0e49\u0e4a\u0e4b\u0e4c\u0e4e")
LOWER_VOWELS = set("\u0e38\u0e39\u0e3a")
TALL_ASCENDERS = set("ปฝฟฬ")

BKK_TZ = timezone(timedelta(hours=7))

app = FastAPI(title="CSO Auto-PDF LINE Bot", version="1.0.0")


# ==============================================================================
# 1. Ticket Text Parser & Smart Project Routing
# ==============================================================================
def clean_val(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "").replace("\u00a0", " ")).strip()


def is_ticket_message(text: str) -> bool:
    """Ignore casual group chat; trigger only on real service ticket messages."""
    t = (text or "").replace("\u00a0", " ")
    hits = sum(
        1
        for pat in [
            r"Project\s*[:：]",
            r"Cso\s*No\.?\s*[:：]",
            r"Site\s*Name\s*[:：]",
            r"Case\s*Title\s*[:：]",
            r"Serial(?:\s*No\.?)?\s*[:：]",
        ]
        if re.search(pat, t, re.IGNORECASE)
    )
    return hits >= 2


def parse_date_parts(raw: str) -> Dict[str, str]:
    s = (raw or "").strip()
    if not s:
        return {"dd": "", "mm": "", "yyyy": "", "yy": ""}
    # YYYY-MM-DD / YYYY/MM/DD
    m = re.search(r"(\d{4})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{1,2})", s)
    if m:
        yyyy, mm, dd = m.group(1), m.group(2).zfill(2), m.group(3).zfill(2)
        return {"dd": dd, "mm": mm, "yyyy": yyyy, "yy": yyyy[-2:]}
    # DD/MM/YYYY or DD/MM/YY
    m = re.search(r"(\d{1,2})\s*[/\-.]\s*(\d{1,2})\s*[/\-.]\s*(\d{2,4})", s)
    if m:
        dd, mm = m.group(1).zfill(2), m.group(2).zfill(2)
        yyyy = ("20" + m.group(3)) if len(m.group(3)) == 2 else m.group(3).zfill(4)
        return {"dd": dd, "mm": mm, "yyyy": yyyy, "yy": yyyy[-2:]}
    # DD-MMM-YYYY
    months = {
        "jan": "01", "feb": "02", "mar": "03", "apr": "04",
        "may": "05", "jun": "06", "jul": "07", "aug": "08",
        "sep": "09", "oct": "10", "nov": "11", "dec": "12",
    }
    m = re.search(r"(\d{1,2})[\s\-/]+([A-Za-z]{3})[a-z]*[\s\-/]+(\d{2,4})", s)
    if m and m.group(2).lower() in months:
        dd = m.group(1).zfill(2)
        mm = months[m.group(2).lower()]
        yyyy = ("20" + m.group(3)) if len(m.group(3)) == 2 else m.group(3).zfill(4)
        return {"dd": dd, "mm": mm, "yyyy": yyyy, "yy": yyyy[-2:]}
    return {"dd": "", "mm": "", "yyyy": "", "yy": ""}


def parse_time_parts(raw: str) -> Dict[str, str]:
    m = re.search(r"(\d{1,2})[:.](\d{2})", raw or "")
    if not m:
        return {"hh": "", "mi": ""}
    return {"hh": m.group(1).zfill(2), "mi": m.group(2).zfill(2)}


def parse_ticket(raw_text: str) -> Dict[str, str]:
    text = (raw_text or "").replace("\r\n", "\n").replace("\u00a0", " ")
    lines = text.split("\n")

    def grab(pattern: str) -> str:
        m = re.search(pattern, text, re.IGNORECASE | re.MULTILINE)
        return clean_val(m.group(1)) if m else ""

    case_id = grab(r"^[ \t]*Case[ \t]*ID[ \t]*[:：][ \t]*([^\n]*)$")
    if not case_id:
        for line in lines:
            t = clean_val(line)
            if re.fullmatch(r"\d{8,12}", t):
                case_id = t
                break

    sub = grab(r"^[ \t]*Sub[ \t]*[:：][ \t]*([^\n]*)$")
    customer_id = (
        grab(r"^[ \t]*Cso[ \t]*No\.?[ \t]*[:：][ \t]*([^\n]*)$")
        or grab(r"^[ \t]*Customer[ \t]*ID[ \t]*[:：][ \t]*([^\n]*)$")
    )
    project = grab(r"^[ \t]*Project[ \t]*[:：][ \t]*([^\n]*)$")
    site_name = grab(r"^[ \t]*Site[ \t]*Name[ \t]*[:：][ \t]*([^\n]*)$")
    site_address = grab(r"^[ \t]*Site[ \t]*Address[ \t]*[:：][ \t]*([^\n]*)$")
    contact_person = grab(r"^[ \t]*Customer[ \t]*Name[ \t]*[:：][ \t]*([^\n]*)$")
    tel = grab(r"^[ \t]*Customer[ \t]*Tel\.?[ \t]*[:：][ \t]*([^\n]*)$")
    product_desc = grab(r"^[ \t]*Product[ \t]*Description[ \t]*[:：][ \t]*([^\n]*)$")
    raw_prod_name = grab(r"^[ \t]*Product[ \t]*Name[ \t]*[:：][ \t]*([^\n]*)$")
    product = product_desc or raw_prod_name
    inferred_brand = raw_prod_name or (product.split()[0] if product else "")
    serial = grab(r"^[ \t]*Serial(?:[ \t]*No\.?)?[ \t]*[:：][ \t]*([^\n]*)$")
    req_date = grab(r"^[ \t]*(?:Req(?:uest)?|Receive(?:d)?)\.?[ \t]*Date[ \t]*[:：=]?[ \t]*([^\n]+)$")
    req_time = grab(r"^[ \t]*(?:Req(?:uest)?|Receive(?:d)?)\.?[ \t]*Time[ \t]*[:：=]?[ \t]*([^\n]+)$")
    if not req_time and req_date:
        tm = re.search(r"(\d{1,2}[:.]\d{2})", req_date)
        if tm:
            req_time = tm.group(1)
    problem = grab(r"^[ \t]*Case[ \t]*Title[ \t]*[:：][ \t]*([^\n]*)$")

    # Mission: split Product Description into สินค้า + รุ่น
    p_words = product.split()
    if len(p_words) >= 3:
        mission_product = " ".join(p_words[:2])
        mission_model = " ".join(p_words[2:])
    elif len(p_words) == 2:
        mission_product, mission_model = p_words[0], p_words[1]
    else:
        mission_product, mission_model = inferred_brand, product

    # Mission room: Thai consonant ก-ฮ + dot + digits (e.g. ท.0019)
    rm = re.search(r"([ก-ฮ]\.\s*\d+(?:[/\-]\d+)?)", f"{site_address} {site_name}")
    mission_room = re.sub(r"\s+", "", rm.group(1)) if rm else ""

    # GSB province
    prov_text = f"{site_address} {site_name}"
    pm = re.search(r"(?:จังหวัด|จ\.)\s*([ก-๙]+)", prov_text)
    if pm:
        gsb_province = pm.group(1)
    elif re.search(r"กรุงเทพ|กทม", prov_text, re.IGNORECASE):
        gsb_province = "กทม"
    else:
        gsb_province = ""

    # AGS product type
    dev_lower = f"{product} {problem}".lower()
    if re.search(r"printer|laserjet|inkjet|toner|deskjet|officejet|m\d{3}|e4\d{4}", dev_lower):
        ags_product_type = "Printer"
    else:
        ags_product_type = "PC"

    return {
        "caseId": case_id,
        "sub": sub,
        "customerId": customer_id,
        "project": project,
        "siteName": site_name,
        "siteAddress": site_address,
        "contactPerson": contact_person,
        "tel": tel,
        "productName": inferred_brand,
        "product": product,
        "serial": serial,
        "reqDate": req_date,
        "reqTime": req_time,
        "problem": problem,
        "missionProduct": mission_product,
        "missionModel": mission_model,
        "missionRoom": mission_room,
        "gsbProvince": gsb_province,
        "agsProductType": ags_product_type,
    }


def select_templates(data: Dict[str, str]) -> Tuple[List[str], str]:
    proj = (data.get("project") or "").lower()
    dev = f"{data.get('productName', '')} {data.get('product', '')} {data.get('problem', '')}".lower()

    if "leeka" in proj:
        is_other = bool(re.search(r"fuji|xerox|brother|epson|canon|kyocera|ricoh|oki|lexmark|pantum|samsung", dev))
        is_hp = bool(re.search(r"\bhp\b|laserjet|officejet|deskjet|designjet|pagewide|e4\d{4}", dev)) and not is_other
        if is_hp:
            return ["hp", "ags"], "Leeka (HP) → ใบงาน HPI + AGS"
        return ["ags"], "Leeka (รุ่นอื่น) → ใบงาน AGS"

    if "gsb" in proj or "ออมสิน" in proj:
        is_passbook = bool(re.search(r"passbook|plq|pr2|olivetti|tally|พิมพ์สมุด|เครื่องปริ้น|printer", dev))
        if is_passbook:
            return ["gsb"], "GSB (Passbook/Printer) → ใบงาน GSB"
        return ["hp", "gsb"], "GSB (PC) → ใบงาน HPI + GSB"

    if any(k in proj for k in ["ghb", "egat", "ธอส", "กฟผ"]):
        return ["mission", "hp"], "GHB / EGAT → ใบงาน Mission + HPI"

    return ["hp"], "โปรเจกต์ทั่วไป → ใบงาน HPI"


def get_hp_case_id(data: Dict[str, str]) -> str:
    cid = data.get("caseId", "")
    try:
        sub_num = int((data.get("sub") or "").strip())
        if cid and sub_num >= 2:
            return f"{cid}-{sub_num}"
    except ValueError:
        pass
    return cid


def get_ags_cso_no(data: Dict[str, str]) -> str:
    cid, sub = data.get("caseId", ""), data.get("sub", "")
    if cid and sub:
        return f"{cid}-{sub}"
    return cid or data.get("customerId", "")


# ==============================================================================
# 2. Pillow A4 Form Renderer (Dual-Font Thai + Latin/Digits, Pure Black)
# ==============================================================================
def get_font(size_px: int, bold: bool = False) -> Tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int]:
    f_th = ImageFont.truetype(FONT_TH_BOLD if bold else FONT_TH_REG, size_px, layout_engine=ImageFont.Layout.BASIC)
    f_en = ImageFont.truetype(FONT_EN_BOLD if bold else FONT_EN_REG, size_px, layout_engine=ImageFont.Layout.BASIC)
    return (f_th, f_en, size_px)


def text_width(draw: ImageDraw.ImageDraw, text: str, font_pair: Tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int]) -> float:
    f_th, f_en, _ = font_pair
    total = 0.0
    for run in re.findall(r"[\u0e00-\u0e7f]+|[^\u0e00-\u0e7f]+", text or ""):
        if "\u0e00" <= run[0] <= "\u0e7f":
            for ch in run:
                if ch not in THAI_COMBINING:
                    total += draw.textlength(ch, font=f_th)
        else:
            total += draw.textlength(run, font=f_en)
    return total


def draw_mixed(
    draw: ImageDraw.ImageDraw,
    x: float,
    y: float,
    text: str,
    font_pair: Tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int],
):
    f_th, f_en, size = font_pair
    cur_x = float(x)
    for run in re.findall(r"[\u0e00-\u0e7f]+|[^\u0e00-\u0e7f]+", text or ""):
        if not ("\u0e00" <= run[0] <= "\u0e7f"):
            draw.text((cur_x, y), run, fill=(0, 0, 0), font=f_en)
            cur_x += draw.textlength(run, font=f_en)
        else:
            i = 0
            while i < len(run):
                ch = run[i]
                i += 1
                marks = []
                while i < len(run) and run[i] in THAI_COMBINING:
                    marks.append(run[i])
                    i += 1
                draw.text((cur_x, y), ch, fill=(0, 0, 0), font=f_th)
                base_w = draw.textlength(ch, font=f_th)
                has_upper = any(m in UPPER_VOWELS for m in marks)
                for m in marks:
                    mb = draw.textbbox((0, 0), m, font=f_th)
                    mark_vis_w = mb[2] - mb[0]
                    if m in LOWER_VOWELS:
                        mx = cur_x + base_w * 0.55 - mark_vis_w / 2 - mb[0]
                        dy = 0
                    else:
                        shift_left = size * 0.14 if ch in TALL_ASCENDERS else 0
                        mx = cur_x + base_w * 0.52 - mark_vis_w / 2 - mb[0] - shift_left
                        dy = -round(size * 0.24) if (m in TONE_MARKS and has_upper) else 0
                    draw.text((mx, y + dy), m, fill=(0, 0, 0), font=f_th)
                cur_x += base_w


def draw_smart_text(
    draw: ImageDraw.ImageDraw,
    text: str,
    x: float,
    y: float,
    max_w: float,
    line_h: float,
    max_lines: int,
    font_pair: Tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int],
):
    raw = (text or "").strip()
    if not raw:
        return
    if "\n" not in raw and text_width(draw, raw, font_pair) <= max_w * 0.72:
        w = text_width(draw, raw, font_pair)
        draw_mixed(draw, x + (max_w - w) / 2, y, raw, font_pair)
        return

    line_idx = 0
    for para in raw.split("\n"):
        curr = ""
        i = 0
        while i < len(para):
            ch = para[i]
            i += 1
            cluster = ch
            while i < len(para) and para[i] in THAI_COMBINING:
                cluster += para[i]
                i += 1
            test = curr + cluster
            if text_width(draw, test, font_pair) > max_w and curr:
                draw_mixed(draw, x, y + line_idx * line_h, curr, font_pair)
                line_idx += 1
                if line_idx >= max_lines:
                    return
                curr = "" if cluster == " " else cluster
            else:
                curr = test
        if curr:
            draw_mixed(draw, x, y + line_idx * line_h, curr, font_pair)
            line_idx += 1
            if line_idx >= max_lines:
                return


def draw_digits(
    draw: ImageDraw.ImageDraw,
    digits: str,
    x_pct: float,
    y_pct: float,
    w_pct: float,
    h_pct: float,
    count: int,
    W: int,
    H: int,
):
    padded = (digits or "").ljust(count)[:count]
    start_x = W * x_pct / 100.0
    cell_w = (W * w_pct / 100.0) / count
    y_pos = H * y_pct / 100.0
    font_pair = get_font(round(W * 0.0138), bold=True)
    for i, ch in enumerate(padded):
        if ch.strip():
            cw = text_width(draw, ch, font_pair)
            draw_mixed(draw, start_x + cell_w * (i + 0.5) - cw / 2, y_pos, ch, font_pair)


def draw_centered(
    draw: ImageDraw.ImageDraw,
    text: str,
    x_pct: float,
    y_pct: float,
    w_pct: float,
    font_pair: Tuple[ImageFont.FreeTypeFont, ImageFont.FreeTypeFont, int],
    W: int,
    H: int,
):
    if not text:
        return
    cw = text_width(draw, text, font_pair)
    cx = W * (x_pct + w_pct / 2.0) / 100.0
    draw_mixed(draw, cx - cw / 2.0, H * y_pct / 100.0, text, font_pair)


def draw_check(draw: ImageDraw.ImageDraw, x_pct: float, y_pct: float, w_pct: float, W: int, H: int):
    """Draw a crisp vector checkmark (never depends on Unicode glyph availability)."""
    cx = W * (x_pct + w_pct / 2.0) / 100.0
    cy = H * (y_pct + 0.65) / 100.0
    s = W * 0.0055
    pts = [(cx - s, cy), (cx - s * 0.2, cy + s * 0.85), (cx + s * 1.15, cy - s * 0.95)]
    draw.line(pts, fill=(0, 0, 0), width=max(3, round(W * 0.0022)), joint="curve")


def render_page(tpl: str, data: Dict[str, str]) -> Image.Image:
    bg_map = {
        "hp": TEMPLATES_DIR / "hpi_bg.jpg",
        "ags": TEMPLATES_DIR / "ags_bg.jpg",
        "mission": TEMPLATES_DIR / "mission_bg.jpg",
        "gsb": TEMPLATES_DIR / "gsb_bg.jpg",
    }
    W, H = 1654, 2339  # A4 @ 200 DPI
    img = Image.open(bg_map[tpl]).convert("RGB").resize((W, H), Image.Resampling.LANCZOS)
    draw = ImageDraw.Draw(img)

    now = datetime.now(BKK_TZ)
    svc_d = {
        "dd": f"{now.day:02d}",
        "mm": f"{now.month:02d}",
        "yyyy": f"{now.year:04d}",
        "yy": f"{now.year % 100:02d}",
    }
    rec_d = parse_date_parts(data.get("reqDate", ""))
    rec_t = parse_time_parts(data.get("reqTime", ""))
    short_svc = f"{svc_d['dd']}/{svc_d['mm']}/{svc_d['yy']}"
    short_req = f"{rec_d['dd']}/{rec_d['mm']}/{rec_d['yy']}" if rec_d["dd"] else ""

    if tpl == "hp":
        draw_smart_text(draw, data["project"], W * 0.024, H * 0.1005, W * 0.434, H * 0.013, 2, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["contactPerson"], W * 0.142, H * 0.121, W * 0.315, H * 0.013, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["tel"], W * 0.068, H * 0.1415, W * 0.120, H * 0.013, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["siteName"], W * 0.024, H * 0.1825, W * 0.434, H * 0.0165, 3, get_font(round(W * 0.0132)))
        draw_smart_text(draw, get_hp_case_id(data), W * 0.488, H * 0.1045, W * 0.222, H * 0.016, 1, get_font(round(W * 0.0158), True))
        draw_smart_text(draw, data["customerId"], W * 0.488, H * 0.1555, W * 0.222, H * 0.016, 1, get_font(round(W * 0.0158), True))
        draw_digits(draw, rec_d["dd"] + rec_d["mm"] + rec_d["yyyy"], 73.9, 15.95, 16.4, 1.4, 8, W, H)
        draw_digits(draw, rec_t["hh"] + rec_t["mi"], 90.8, 15.95, 7.8, 1.4, 4, W, H)
        draw_smart_text(draw, data["product"], W * 0.488, H * 0.2155, W * 0.208, H * 0.0135, 2, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["serial"], W * 0.722, H * 0.2125, W * 0.258, H * 0.016, 1, get_font(round(W * 0.0152), True))
        draw_smart_text(draw, data["problem"], W * 0.024, H * 0.2635, W * 0.952, H * 0.016, 2, get_font(round(W * 0.0145)))

        svc_str = svc_d["dd"] + svc_d["mm"] + svc_d["yyyy"]
        for x_pct in [2.3, 27.1, 51.8, 76.7]:
            draw_digits(draw, svc_str, x_pct, 34.35, 14.5, 1.35, 8, W, H)
        draw_digits(draw, svc_str, 20.0, 96.45, 15.2, 1.35, 8, W, H)
        draw_digits(draw, svc_str, 69.9, 96.45, 15.2, 1.35, 8, W, H)

    elif tpl == "ags":
        draw_smart_text(draw, get_ags_cso_no(data), W * 0.732, H * 0.1365, W * 0.218, H * 0.016, 1, get_font(round(W * 0.0158), True))
        draw_smart_text(draw, data["project"], W * 0.234, H * 0.1635, W * 0.256, H * 0.013, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["siteName"], W * 0.234, H * 0.181, W * 0.256, H * 0.0115, 2, get_font(round(W * 0.0115)))
        draw_check(draw, 61.3, 16.45, 1.8, W, H)  # MA
        if data["agsProductType"] == "Printer":
            draw_check(draw, 66.3, 18.25, 1.8, W, H)
        else:
            draw_check(draw, 61.3, 18.25, 1.8, W, H)

        draw_smart_text(draw, data["contactPerson"], W * 0.182, H * 0.212, W * 0.308, H * 0.014, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["tel"], W * 0.093, H * 0.236, W * 0.128, H * 0.014, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["siteAddress"], W * 0.125, H * 0.2605, W * 0.365, H * 0.0115, 2, get_font(round(W * 0.0115)))
        draw_smart_text(draw, data["productName"], W * 0.620, H * 0.212, W * 0.320, H * 0.014, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["product"], W * 0.660, H * 0.236, W * 0.280, H * 0.014, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["serial"], W * 0.584, H * 0.2605, W * 0.356, H * 0.015, 1, get_font(round(W * 0.0145), True))

        dt_font = get_font(round(W * 0.0138), True)
        draw_centered(draw, rec_d["dd"], 6.0, 31.8, 3.9, dt_font, W, H)
        draw_centered(draw, rec_d["mm"], 10.5, 31.8, 3.7, dt_font, W, H)
        draw_centered(draw, rec_d["yy"], 14.7, 31.8, 3.6, dt_font, W, H)
        draw_centered(draw, rec_t["hh"], 19.6, 31.8, 3.2, dt_font, W, H)
        draw_centered(draw, rec_t["mi"], 23.2, 31.8, 3.3, dt_font, W, H)

        draw_centered(draw, svc_d["dd"], 28.6, 31.8, 3.9, dt_font, W, H)
        draw_centered(draw, svc_d["mm"], 33.1, 31.8, 3.7, dt_font, W, H)
        draw_centered(draw, svc_d["yy"], 37.3, 31.8, 3.5, dt_font, W, H)
        draw_centered(draw, svc_d["dd"], 51.6, 31.8, 3.9, dt_font, W, H)
        draw_centered(draw, svc_d["mm"], 56.1, 31.8, 3.7, dt_font, W, H)
        draw_centered(draw, svc_d["yy"], 60.3, 31.8, 3.6, dt_font, W, H)

        draw_smart_text(draw, data["problem"], W * 0.058, H * 0.372, W * 0.880, H * 0.019, 2, get_font(round(W * 0.0145)))
        draw_centered(draw, short_svc, 23.0, 86.2, 15.0, dt_font, W, H)
        draw_centered(draw, short_svc, 67.0, 86.2, 15.0, dt_font, W, H)

    elif tpl == "mission":
        dt_font = get_font(round(W * 0.0138), True)
        draw_smart_text(draw, get_hp_case_id(data), W * 0.764, H * 0.0955, W * 0.156, H * 0.016, 1, get_font(round(W * 0.0152), True))
        draw_smart_text(draw, short_req, W * 0.764, H * 0.1165, W * 0.156, H * 0.016, 1, get_font(round(W * 0.0145), True))
        draw_smart_text(draw, data["project"], W * 0.202, H * 0.1685, W * 0.292, H * 0.014, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["siteName"], W * 0.202, H * 0.1895, W * 0.292, H * 0.020, 2, get_font(round(W * 0.0124)))
        draw_smart_text(draw, data["missionRoom"], W * 0.202, H * 0.2305, W * 0.292, H * 0.015, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["contactPerson"], W * 0.202, H * 0.2895, W * 0.292, H * 0.014, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["tel"], W * 0.202, H * 0.3095, W * 0.292, H * 0.014, 1, get_font(round(W * 0.0138)))

        draw_smart_text(draw, data["missionProduct"], W * 0.555, H * 0.1685, W * 0.208, H * 0.014, 1, get_font(round(W * 0.0138)))
        draw_smart_text(draw, data["missionModel"], W * 0.805, H * 0.1685, W * 0.115, H * 0.014, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["serial"], W * 0.656, H * 0.189, W * 0.260, H * 0.015, 1, get_font(round(W * 0.0145), True))
        draw_smart_text(draw, data["customerId"], W * 0.656, H * 0.249, W * 0.260, H * 0.015, 1, get_font(round(W * 0.0145), True))
        draw_check(draw, 65.8, 28.45, 2.5, W, H)  # ในประกัน

        prob_str = f"- {data['problem']}" if data["problem"] else ""
        draw_smart_text(draw, prob_str, W * 0.200, H * 0.3515, W * 0.295, H * 0.0200, 6, get_font(round(W * 0.0135)))
        draw_centered(draw, short_svc, 20.0, 83.5, 13.5, dt_font, W, H)
        draw_centered(draw, short_svc, 20.0, 92.1, 13.5, dt_font, W, H)

    elif tpl == "gsb":
        dt_font = get_font(round(W * 0.0145), True)
        gsb_contact = " ".join(x for x in [data["contactPerson"], data["tel"]] if x)
        draw_smart_text(draw, data["customerId"] or get_hp_case_id(data), W * 0.185, H * 0.181, W * 0.300, H * 0.016, 1, get_font(round(W * 0.0152), True))
        draw_smart_text(draw, gsb_contact, W * 0.660, H * 0.181, W * 0.275, H * 0.015, 1, get_font(round(W * 0.0132)))
        draw_smart_text(draw, data["siteName"], W * 0.205, H * 0.210, W * 0.280, H * 0.013, 1, get_font(round(W * 0.0124)))
        draw_centered(draw, short_svc, 61.5, 21.0, 15.0, dt_font, W, H)
        draw_smart_text(draw, data["gsbProvince"], W * 0.125, H * 0.2385, W * 0.360, H * 0.015, 1, get_font(round(W * 0.0138)))
        draw_centered(draw, short_svc, 58.5, 23.85, 18.0, dt_font, W, H)
        draw_check(draw, 20.6, 32.8, 2.0, W, H)  # Corrective Maintenance
        draw_smart_text(draw, data["problem"], W * 0.235, H * 0.3465, W * 0.700, H * 0.0200, 2, get_font(round(W * 0.0138)))
        draw_centered(draw, short_svc, 52.0, 69.0, 20.5, dt_font, W, H)
        draw_centered(draw, short_svc, 17.0, 86.85, 22.0, dt_font, W, H)
        draw_centered(draw, short_svc, 63.0, 86.85, 23.0, dt_font, W, H)

    return img


def build_pdf_for_ticket(raw_text: str) -> Tuple[Path, str, List[str], str, Dict[str, str]]:
    data = parse_ticket(raw_text)
    tpls, reason = select_templates(data)
    pages = [render_page(t, data) for t in tpls]

    prefix = "+".join(
        "HPI" if t == "hp" else ("AGS" if t == "ags" else ("MISSION" if t == "mission" else "GSB"))
        for t in tpls
    )
    raw_id = get_hp_case_id(data) or data["customerId"] or "CSO"
    safe_id = re.sub(r"[^a-zA-Z0-9_\-]", "_", raw_id)
    filename = f"{prefix}_{safe_id}.pdf"
    token = uuid.uuid4().hex[:12]
    pdf_path = PDF_CACHE_DIR / f"{token}.pdf"

    pages[0].save(
        pdf_path,
        "PDF",
        resolution=200.0,
        save_all=True,
        append_images=pages[1:],
    )
    cleanup_old_pdfs()
    return pdf_path, filename, tpls, reason, data


def cleanup_old_pdfs(max_age_seconds: int = 86400):
    now = time.time()
    for p in PDF_CACHE_DIR.glob("*.pdf"):
        try:
            if now - p.stat().st_mtime > max_age_seconds:
                p.unlink()
        except OSError:
            pass


# ==============================================================================
# 3. LINE Messaging API Webhook & PDF Download Endpoints
# ==============================================================================
def verify_line_signature(body: bytes, signature: str) -> bool:
    if not LINE_CHANNEL_SECRET:
        return True  # Allow local testing when secret isn't set
    digest = hmac.new(LINE_CHANNEL_SECRET.encode("utf-8"), body, hashlib.sha256).digest()
    expected = base64.b64encode(digest).decode("utf-8")
    return hmac.compare_digest(expected, signature or "")


async def reply_line_flex(reply_token: str, filename: str, download_url: str, reason: str, data: Dict[str, str], page_count: int):
    if not LINE_CHANNEL_ACCESS_TOKEN:
        return
    flex_msg = {
        "type": "flex",
        "altText": f"ใบงานพร้อมดาวน์โหลด: {filename}",
        "contents": {
            "type": "bubble",
            "header": {
                "type": "box",
                "layout": "vertical",
                "backgroundColor": "#0071C5",
                "contents": [
                    {"type": "text", "text": "ใบงานพร้อมพิมพ์ (PDF A4)", "color": "#FFFFFF", "weight": "bold", "size": "md"}
                ],
            },
            "body": {
                "type": "box",
                "layout": "vertical",
                "spacing": "sm",
                "contents": [
                    {"type": "text", "text": f"Project: {data.get('project') or '-'}", "size": "sm", "weight": "bold", "wrap": True},
                    {"type": "text", "text": f"Case ID: {get_hp_case_id(data) or '-'}", "size": "xs", "color": "#334155"},
                    {"type": "text", "text": f"ชุดใบงาน: {reason} ({page_count} หน้า)", "size": "xs", "color": "#005596", "weight": "bold", "wrap": True},
                    {"type": "text", "text": f"ไฟล์: {filename}", "size": "xs", "color": "#64748B", "wrap": True},
                ],
            },
            "footer": {
                "type": "box",
                "layout": "vertical",
                "contents": [
                    {
                        "type": "button",
                        "style": "primary",
                        "color": "#0071C5",
                        "action": {
                            "type": "uri",
                            "label": f"เปิด / ดาวน์โหลด PDF ({page_count} ใบ)",
                            "uri": download_url,
                        },
                    }
                ],
            },
        },
    }
    async with httpx.AsyncClient(timeout=15.0) as client:
        await client.post(
            "https://api.line.me/v2/bot/message/reply",
            headers={
                "Authorization": f"Bearer {LINE_CHANNEL_ACCESS_TOKEN}",
                "Content-Type": "application/json",
            },
            json={"replyToken": reply_token, "messages": [flex_msg]},
        )


@app.get("/")
async def health():
    return {"status": "ok", "service": "CSO Auto-PDF LINE Bot"}


@app.get("/download/{token}/{filename}")
async def download_pdf(token: str, filename: str):
    if not re.fullmatch(r"[a-f0-9]{12}", token):
        raise HTTPException(status_code=400, detail="Invalid token")
    pdf_path = PDF_CACHE_DIR / f"{token}.pdf"
    if not pdf_path.exists():
        raise HTTPException(status_code=404, detail="ไฟล์หมดอายุแล้ว กรุณาส่งข้อความใบงานใหม่อีกครั้ง")
    return FileResponse(
        path=pdf_path,
        media_type="application/pdf",
        filename=filename,
        headers={"Content-Disposition": f'inline; filename="{filename}"'},
    )


@app.post("/webhook")
async def line_webhook(request: Request, x_line_signature: str = Header(default="")):
    body = await request.body()
    if not verify_line_signature(body, x_line_signature):
        raise HTTPException(status_code=400, detail="Invalid LINE signature")

    payload = await request.json()
    base_url = PUBLIC_BASE_URL or str(request.base_url).rstrip("/")
    if base_url.startswith("http://") and "localhost" not in base_url and "127.0.0.1" not in base_url:
        base_url = "https://" + base_url[len("http://"):]

    for event in payload.get("events", []):
        if event.get("type") == "message" and event.get("message", {}).get("type") == "text":
            text = event["message"].get("text", "")
            if not is_ticket_message(text):
                continue
            pdf_path, filename, tpls, reason, data = build_pdf_for_ticket(text)
            token = pdf_path.stem
            download_url = f"{base_url}/download/{token}/{filename}"
            reply_token = event.get("replyToken")
            if reply_token:
                await reply_line_flex(reply_token, filename, download_url, reason, data, len(tpls))

    return JSONResponse({"status": "ok"})
