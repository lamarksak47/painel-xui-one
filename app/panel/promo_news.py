"""Banner e vídeo de apresentação das novidades (sincronia
Filmes/Séries).

Na tela de sincronia de Filmes o cliente liga/desliga, só dos
filmes, "gerar banner das novidades" e "gerar vídeo de
apresentação das novidades"; na de Séries, só das séries — uma
tela não interfere na outra. Com alguma das opções ligada
naquele tipo, ao fim de cada sincronia (manual e automática)
que trouxer item novo, um trabalho em segundo plano monta:

- um banner quadrado (1080x1080, pronto para divulgar) com as
  capas novas, título e data, no visual do painel e com a logo
  do cliente daquele tipo, se houver logo configurada no bloco
  Logo nas capas;
- um vídeo curto vertical (720x1280) apresentando as capas
  novas uma a uma, com abertura e fechamento, reaproveitando o
  motor do Canal de jogos (Pillow desenha cada quadro, o
  FFmpeg gera um trechinho por quadro e junta pelo demuxer
  concat — sem comando gigante).

Sem novidade na sincronia, nada é gerado. Conteúdo adulto fica
fora do material de divulgação. Quando entram centenas de
novos de uma vez, o banner e o vídeo mostram as primeiras
MAX_SHOWN novidades que entraram na sincronia (na ordem em que
entraram) e a contagem total aparece no material ("+ N outras
novidades") — nunca um banner ilegível com centenas de capas.

Os arquivos são mídia de divulgação gerada por nós e ficam na
nossa máquina, isolados por painel, com download autenticado
pelo próprio painel (sem endereço público). Retenção limitada:
ficam só as últimas MAX_HISTORY gerações de cada tipo; as mais
antigas são apagadas do disco. Gerar nunca trava nem quebra a
sincronia: falha de capa vira capa desenhada com o título, e
falha de geração vira aviso no bloco/log, sem apagar nada.
"""
import io
import json
import math
import os
import random
import re
import secrets
import shutil
import struct
import tempfile
import time
import wave
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from zoneinfo import ZoneInfo

from PIL import Image, ImageDraw, ImageFilter, ImageOps

from . import canal_jogos as canal_jg
from . import cover_logo
from .normalize import normalize

SETTING_KEY = "promo_news_config"
KINDS = ("movie", "series")
LABELS = {"movie": "Filmes", "series": "Séries"}
# Capas mostradas no banner/vídeo: as primeiras que entraram.
MAX_SHOWN = 12
# Gerações guardadas por tipo (as mais antigas saem do disco).
MAX_HISTORY = 5
BANNER_W, BANNER_H = 1080, 1080
VIDEO_W, VIDEO_H = 720, 1280
FPS = 25
INTRO_SECONDS = 2.2
COVER_SECONDS = 1.3
OUTRO_SECONDS = 2.6

_GEN_RE = re.compile(r"^[a-f0-9]{16}$")
_FILE_RE = re.compile(r"^[a-f0-9]{16}-(banner\.jpg|video\.mp4)$")

# Visual do painel (style.css): fundo escuro azulado + verde-água.
_BG_TOP = (10, 14, 19)
_BG_BOTTOM = (13, 26, 36)
_PANEL = (17, 24, 35)
_BORDER = (33, 48, 68)
_TEXT = (232, 238, 246)
_MUTED = (148, 167, 189)
_ACCENT = (20, 184, 166)
_ACCENT_LIGHT = (94, 234, 212)
_ACCENT_INK = (4, 33, 29)


class PromoError(Exception):
    """Motivo claro de o banner/vídeo não ter sido gerado (a
    sincronia e o catálogo ficam como estavam)."""


# ---------------- configuração + histórico ----------------
def _clean_file(raw, suffix):
    if not isinstance(raw, dict):
        return None
    name = str(raw.get("file") or "")
    if not _FILE_RE.match(name) or not name.endswith(suffix):
        return None
    try:
        size = max(0, int(raw.get("size") or 0))
    except (TypeError, ValueError):
        size = 0
    out = {"file": name, "size": size}
    if suffix == ".mp4":
        try:
            out["duration"] = round(
                float(raw.get("duration") or 0), 1)
        except (TypeError, ValueError):
            out["duration"] = 0
    return out


def _clean_history(raw):
    out = []
    for entry in raw or []:
        if not isinstance(entry, dict):
            continue
        gen_id = str(entry.get("id") or "")
        if not _GEN_RE.match(gen_id):
            continue
        banner = _clean_file(entry.get("banner"), ".jpg")
        video = _clean_file(entry.get("video"), ".mp4")
        if not banner and not video:
            continue
        try:
            new_count = max(0, int(entry.get("new_count") or 0))
            shown = max(0, int(entry.get("shown_count") or 0))
        except (TypeError, ValueError):
            new_count, shown = 0, 0
        out.append({
            "id": gen_id,
            "created_at": str(entry.get("created_at") or "")[:20],
            "date_label": str(entry.get("date_label") or "")[:10],
            "sync_job_id": str(entry.get("sync_job_id") or "")[:80],
            "new_count": new_count,
            "shown_count": shown,
            "titles": [str(t)[:160] for t in
                       (entry.get("titles") or [])][:MAX_SHOWN],
            "banner": banner,
            "video": video,
            "warning": str(entry.get("warning") or "")[:300],
        })
        if len(out) >= MAX_HISTORY:
            break
    return out


def clean_kind_config(raw):
    cfg = raw if isinstance(raw, dict) else {}
    return {
        "banner_enabled": bool(cfg.get("banner_enabled")),
        "video_enabled": bool(cfg.get("video_enabled")),
        "history": _clean_history(cfg.get("history")),
        "last_error": str(cfg.get("last_error") or "")[:400],
    }


def clean_config(raw):
    cfg = raw if isinstance(raw, dict) else {}
    return {kind: clean_kind_config(cfg.get(kind)) for kind in KINDS}


def load_config(db):
    raw = db.get_setting(SETTING_KEY)
    try:
        cfg = json.loads(raw) if raw else {}
    except Exception:
        cfg = {}
    return clean_config(cfg)


def save_config(db, cfg):
    cfg = clean_config(cfg)
    db.set_setting(SETTING_KEY, json.dumps(cfg, ensure_ascii=False))
    return cfg


def enabled_for(cfg, kind):
    """(banner_ligado, vídeo_ligado) daquele tipo."""
    if kind not in KINDS:
        return False, False
    one = clean_config(cfg)[kind]
    return one["banner_enabled"], one["video_enabled"]


# ---------------- arquivos (isolados por painel) ----------------
def panel_dir(data_dir, panel_id):
    return os.path.join(data_dir, "promo-novidades",
                        str(int(panel_id)))


def kind_dir(data_dir, panel_id, kind):
    if kind not in KINDS:
        raise PromoError("Tipo inválido (movie ou series).")
    return os.path.join(panel_dir(data_dir, panel_id), kind)


def file_path(data_dir, panel_id, kind, filename):
    """Caminho do arquivo gerado, só com nome válido e dentro da
    pasta daquele painel/tipo (nada de caminho inventado)."""
    name = os.path.basename(str(filename or ""))
    if not _FILE_RE.match(name):
        return None
    return os.path.join(kind_dir(data_dir, panel_id, kind), name)


def _remove_quiet(path):
    try:
        os.remove(path)
    except OSError:
        pass


def record_generation(db, data_dir, panel_id, kind, entry):
    """Guarda a geração no histórico daquele tipo e aplica a
    retenção: só as últimas MAX_HISTORY ficam; arquivo de
    geração antiga (ou órfão na pasta daquele tipo) sai do
    disco. O outro tipo não é tocado."""
    cfg = load_config(db)
    one = cfg[kind]
    history = [entry] + [e for e in one["history"]
                         if e["id"] != entry["id"]]
    kept = history[:MAX_HISTORY]
    one["history"] = kept
    one["last_error"] = ""
    save_config(db, cfg)
    referenced = set()
    for e in kept:
        for key in ("banner", "video"):
            if e.get(key):
                referenced.add(e[key]["file"])
    folder = kind_dir(data_dir, panel_id, kind)
    try:
        names = os.listdir(folder)
    except OSError:
        names = []
    for name in names:
        if _FILE_RE.match(name) and name not in referenced:
            _remove_quiet(os.path.join(folder, name))
    return kept


def set_last_error(db, kind, message):
    try:
        cfg = load_config(db)
        cfg[kind]["last_error"] = str(message or "")[:400]
        save_config(db, cfg)
    except Exception:
        pass


# ---------------- seleção das novidades ----------------
def select_items(items, limit=MAX_SHOWN):
    """As novidades que aparecem no material: as primeiras que
    entraram na sincronia, sem repetir título e sem conteúdo
    adulto. O restante entra só na contagem total."""
    out, seen = [], set()
    for item in items or []:
        if not isinstance(item, dict) or item.get("adult"):
            continue
        name = str(item.get("name") or "").strip()
        if not name:
            continue
        key = normalize(name)
        if key in seen:
            continue
        seen.add(key)
        out.append({
            "name": name[:160],
            "cover": str(item.get("cover") or "").strip(),
            "category": str(item.get("category") or "")[:120],
        })
        if len(out) >= limit:
            break
    return out


def _download_cover(url):
    """Download da capa com a mesma proteção da logo nas capas
    (só http/https público, com limite de tamanho)."""
    return cover_logo.download_cover(url)


def fetch_covers(items, download_fn=None, progress_cb=None):
    """Baixa as capas escolhidas em paralelo. Capa que falha
    (link quebrado, endereço não público, arquivo inválido)
    vira None e o desenho usa a capa desenhada com o título —
    uma capa ruim nunca impede o banner/vídeo. Devolve
    (entradas, falhas): entradas = [(item, imagem|None)]."""
    download = download_fn or _download_cover
    results = [None] * len(items)
    failures = 0
    todo = [(i, it) for i, it in enumerate(items) if it.get("cover")]

    def _one(pair):
        idx, item = pair
        try:
            data = download(item["cover"])
            img = Image.open(io.BytesIO(data))
            img.load()
            img = ImageOps.exif_transpose(img).convert("RGB")
            img.thumbnail((600, 900), Image.LANCZOS)
            return idx, img
        except Exception:
            return idx, None

    if todo:
        with ThreadPoolExecutor(max_workers=6) as pool:
            done = 0
            for idx, img in pool.map(_one, todo):
                results[idx] = img
                if img is None:
                    failures += 1
                done += 1
                if progress_cb:
                    progress_cb(done, len(todo))
    entries = [(item, results[i]) for i, item in enumerate(items)]
    return entries, failures


# ---------------- desenho (Pillow, visual do painel) ----------------
def _font(size, bold=True):
    return canal_jg._font(size, bold)


def _fit(draw, text, max_width, start_size, bold=True, min_size=14):
    return canal_jg._fit_font(draw, text, max_width, start_size,
                              bold=bold, min_size=min_size)


def _truncate(draw, text, font, max_width):
    return canal_jg._truncate(draw, text, font, max_width)


def _background(width, height):
    img = Image.new("RGB", (width, height), _BG_TOP)
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line([(0, y), (width, y)], fill=(
            int(_BG_TOP[0] + (_BG_BOTTOM[0] - _BG_TOP[0]) * t),
            int(_BG_TOP[1] + (_BG_BOTTOM[1] - _BG_TOP[1]) * t),
            int(_BG_TOP[2] + (_BG_BOTTOM[2] - _BG_TOP[2]) * t)))
    # Brilho verde-água discreto no topo e grade fina, como o
    # fundo do painel.
    glow = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    gd = ImageDraw.Draw(glow)
    gd.ellipse([-width * 0.25, -height * 0.45,
                width * 0.75, height * 0.25],
               fill=_ACCENT + (46,))
    gd.ellipse([width * 0.55, height * 0.72,
                width * 1.3, height * 1.25],
               fill=_ACCENT + (30,))
    img = Image.alpha_composite(
        img.convert("RGBA"),
        glow.filter(ImageFilter.GaussianBlur(90)))
    draw = ImageDraw.Draw(img, "RGBA")
    step = 54
    for x in range(0, width, step):
        draw.line([(x, 0), (x, height)], fill=_BORDER + (36,))
    for y in range(0, height, step):
        draw.line([(0, y), (width, y)], fill=_BORDER + (36,))
    return img


def _paste_logo(img, logo_img, box):
    """Logo do cliente (a mesma do bloco Logo nas capas daquele
    tipo) dentro da caixa, sem distorcer. Sem logo, nada."""
    if logo_img is None:
        return
    x, y, w, h = box
    logo = logo_img.convert("RGBA")
    bbox = logo.getchannel("A").getbbox()
    if bbox:
        logo = logo.crop(bbox)
    scale = min(w / logo.width, h / logo.height)
    logo = logo.resize(
        (max(1, round(logo.width * scale)),
         max(1, round(logo.height * scale))), Image.LANCZOS)
    img.alpha_composite(
        logo, (x + (w - logo.width) // 2,
               y + (h - logo.height) // 2))


def _pill(draw, x, y, text, font_size=24):
    font = _font(font_size)
    box = draw.textbbox((0, 0), text, font=font)
    w = box[2] - box[0] + 36
    h = font_size + 20
    draw.rounded_rectangle([x, y, x + w, y + h], radius=h // 2,
                           fill=_ACCENT)
    draw.text((x + 18, y + 8), text, font=font, fill=_ACCENT_INK)
    return w, h


def _initials(name):
    words = [w for w in re.split(r"\s+", str(name or "")) if w]
    letters = "".join(w[0] for w in words[:2]).upper()
    return letters or "?"


def placeholder_cover(name, width, height):
    """Capa desenhada para item sem capa (ou capa que falhou):
    fundo no visual do painel, iniciais e título."""
    img = Image.new("RGB", (width, height), _PANEL)
    draw = ImageDraw.Draw(img, "RGBA")
    for y in range(height):
        t = y / max(1, height - 1)
        draw.line([(0, y), (width, y)], fill=(
            int(17 + 10 * t), int(24 + 22 * t),
            int(35 + 30 * (1 - t))))
    draw.ellipse([width * 0.22, height * 0.16,
                  width * 0.78, height * 0.16 + width * 0.56],
                 outline=_ACCENT + (200,), width=max(3, width // 60))
    font = _font(max(28, width // 4))
    text = _initials(name)
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((width - (box[2] - box[0])) / 2,
               height * 0.16 + width * 0.28
               - (box[3] - box[1]) / 2 - box[1]),
              text, font=font, fill=_ACCENT_LIGHT)
    title_font = _fit(draw, str(name or ""), width - 24,
                      max(18, width // 11), min_size=13)
    title = _truncate(draw, str(name or ""), title_font, width - 24)
    box = draw.textbbox((0, 0), title, font=title_font)
    draw.text(((width - (box[2] - box[0])) / 2, height * 0.78),
              title, font=title_font, fill=_TEXT)
    return img


def _poster(entry, width, height):
    item, img = entry
    if img is None:
        poster = placeholder_cover(item["name"], width, height)
    else:
        poster = ImageOps.fit(img.convert("RGB"), (width, height),
                              method=Image.LANCZOS)
    # Cantos arredondados + borda, como os cartões do painel.
    mask = Image.new("L", (width, height), 0)
    md = ImageDraw.Draw(mask)
    md.rounded_rectangle([0, 0, width - 1, height - 1],
                         radius=max(8, width // 18), fill=255)
    out = Image.new("RGBA", (width, height), (0, 0, 0, 0))
    out.paste(poster, (0, 0), mask)
    draw = ImageDraw.Draw(out)
    draw.rounded_rectangle([0, 0, width - 1, height - 1],
                           radius=max(8, width // 18),
                           outline=_BORDER + (255,),
                           width=max(2, width // 90))
    return out


def _grid_cols(n):
    if n <= 3:
        return max(1, n)
    if n == 4:
        return 2
    if n <= 6:
        return 3
    return 4


def _draw_grid(img, entries, area, title_size=22):
    """Grade de capas com o título embaixo de cada uma."""
    x0, y0, x1, y1 = area
    n = len(entries)
    cols = _grid_cols(n)
    rows = math.ceil(n / cols)
    gap = 18
    cell_w = (x1 - x0 - gap * (cols - 1)) / cols
    cell_h = (y1 - y0 - gap * (rows - 1)) / rows
    title_h = title_size + 12
    poster_h = min(cell_h - title_h, cell_w * 1.5)
    poster_w = poster_h / 1.5
    if poster_w > cell_w:
        poster_w = cell_w
        poster_h = poster_w * 1.5
    draw = ImageDraw.Draw(img)
    for idx, entry in enumerate(entries):
        col, row = idx % cols, idx // cols
        cx = x0 + col * (cell_w + gap) + cell_w / 2
        top = y0 + row * (cell_h + gap) \
            + (cell_h - title_h - poster_h) / 2
        poster = _poster(entry, round(poster_w), round(poster_h))
        img.alpha_composite(
            poster, (round(cx - poster_w / 2), round(top)))
        font = _fit(draw, entry[0]["name"], cell_w, title_size,
                    bold=False, min_size=13)
        title = _truncate(draw, entry[0]["name"], font, cell_w)
        box = draw.textbbox((0, 0), title, font=font)
        draw.text((cx - (box[2] - box[0]) / 2,
                   top + poster_h + 6),
                  title, font=font, fill=_TEXT)


def _title_lines(kind):
    return ("Novidades em filmes" if kind == "movie"
            else "Novidades em séries")


def _count_text(kind, new_count):
    if kind == "movie":
        return ("1 filme novo" if new_count == 1
                else f"{new_count} filmes novos")
    return ("1 série nova ou atualizada" if new_count == 1
            else f"{new_count} séries novas ou atualizadas")


def render_banner(kind, entries, new_count, date_label,
                  logo_img=None):
    """Banner quadrado de divulgação (1080x1080)."""
    img = _background(BANNER_W, BANNER_H)
    draw = ImageDraw.Draw(img)
    margin = 56
    _pill(draw, margin, 48, "NOVIDADES", 24)
    _paste_logo(img, logo_img,
                (BANNER_W - margin - 260, 34, 260, 96))
    title = _title_lines(kind)
    font = _fit(draw, title, BANNER_W - 2 * margin, 66,
                min_size=34)
    draw.text((margin, 112), title, font=font, fill=_TEXT)
    subtitle = f"{date_label}  •  {_count_text(kind, new_count)}"
    draw.text((margin, 192), subtitle, font=_font(30, bold=False),
              fill=_MUTED)
    draw.line([(margin, 242), (BANNER_W - margin, 242)],
              fill=_ACCENT + (255,), width=4)
    _draw_grid(img, entries,
               (margin, 266, BANNER_W - margin, 958),
               title_size=22)
    extra = max(0, new_count - len(entries))
    footer = (f"+ {extra} outras novidades" if extra
              else "Confira as novidades no catálogo")
    font = _font(30)
    box = draw.textbbox((0, 0), footer, font=font)
    draw.text(((BANNER_W - (box[2] - box[0])) / 2, 990), footer,
              font=font, fill=_ACCENT_LIGHT)
    return img.convert("RGB")


def _wrap(draw, text, font, max_width, max_lines=2):
    words = str(text or "").split()
    lines, current = [], ""
    for word in words:
        trial = f"{current} {word}".strip()
        box = draw.textbbox((0, 0), trial, font=font)
        if box[2] - box[0] <= max_width or not current:
            current = trial
        else:
            lines.append(current)
            current = word
            if len(lines) == max_lines:
                break
    if current and len(lines) < max_lines:
        lines.append(current)
    if lines:
        lines[-1] = _truncate(draw, lines[-1], font, max_width)
    return lines


def _center_text(draw, text, y, font, fill, width=VIDEO_W):
    box = draw.textbbox((0, 0), text, font=font)
    draw.text(((width - (box[2] - box[0])) / 2, y), text,
              font=font, fill=fill)
    return box[3] - box[1]


def render_video_frames(kind, entries, new_count, date_label,
                        logo_img=None):
    """Quadros do vídeo vertical: abertura, uma capa por vez e
    fechamento com a grade. Devolve [(imagem, segundos)]."""
    frames = []
    # Abertura.
    img = _background(VIDEO_W, VIDEO_H)
    draw = ImageDraw.Draw(img)
    _paste_logo(img, logo_img, (VIDEO_W // 2 - 170, 70, 340, 130))
    _pill_font = _font(26)
    _pill_box = draw.textbbox((0, 0), "NOVIDADES", font=_pill_font)
    _pill_w = _pill_box[2] - _pill_box[0] + 36
    _pill(draw, (VIDEO_W - _pill_w) // 2, 240, "NOVIDADES", 26)
    title = _title_lines(kind)
    font = _fit(draw, title, VIDEO_W - 80, 58, min_size=32)
    lines = _wrap(draw, title, font, VIDEO_W - 80, max_lines=2)
    y = 330
    for line in lines:
        y += _center_text(draw, line, y, font, _TEXT) + 14
    _center_text(draw, date_label, y + 16, _font(32, bold=False),
                 _MUTED)
    _center_text(draw, _count_text(kind, new_count), y + 64,
                 _font(34), _ACCENT_LIGHT)
    _draw_grid(img, entries[:6], (48, 700, VIDEO_W - 48, 1180),
               title_size=19)
    frames.append((img.convert("RGB"), INTRO_SECONDS))
    # Uma capa por vez.
    total = len(entries)
    for idx, entry in enumerate(entries, 1):
        item, cover = entry
        if cover is not None:
            bg = ImageOps.fit(cover.convert("RGB"),
                              (VIDEO_W, VIDEO_H),
                              method=Image.LANCZOS)
            bg = bg.filter(ImageFilter.GaussianBlur(36))
            veil = Image.new("RGBA", (VIDEO_W, VIDEO_H),
                             (4, 8, 14, 168))
            img = Image.alpha_composite(bg.convert("RGBA"), veil)
        else:
            img = _background(VIDEO_W, VIDEO_H)
        draw = ImageDraw.Draw(img)
        _paste_logo(img, logo_img,
                    (VIDEO_W - 48 - 190, 36, 190, 74))
        _pill(draw, 48, 44, "NOVO" if kind == "movie"
              else "NOVIDADE", 24)
        poster = _poster(entry, 440, 660)
        img.alpha_composite(poster, ((VIDEO_W - 440) // 2, 170))
        font = _fit(draw, item["name"], VIDEO_W - 80, 42,
                    min_size=24)
        lines = _wrap(draw, item["name"], font, VIDEO_W - 80,
                      max_lines=2)
        y = 866
        for line in lines:
            y += _center_text(draw, line, y, font, _TEXT) + 10
        if item.get("category"):
            _center_text(
                draw,
                _truncate(draw, item["category"],
                          _font(27, bold=False), VIDEO_W - 100),
                y + 8, _font(27, bold=False), _MUTED)
        # Progresso: barra + posição.
        bar_y = VIDEO_H - 92
        draw.rounded_rectangle([48, bar_y, VIDEO_W - 48, bar_y + 10],
                               radius=5, fill=_BORDER + (255,))
        fill_w = (VIDEO_W - 96) * idx / total
        draw.rounded_rectangle(
            [48, bar_y, 48 + fill_w, bar_y + 10], radius=5,
            fill=_ACCENT + (255,))
        _center_text(draw, f"{idx} de {total}", bar_y + 24,
                     _font(26, bold=False), _MUTED)
        frames.append((img.convert("RGB"), COVER_SECONDS))
    # Fechamento.
    img = _background(VIDEO_W, VIDEO_H)
    draw = ImageDraw.Draw(img)
    _paste_logo(img, logo_img, (VIDEO_W // 2 - 170, 64, 340, 124))
    extra = max(0, new_count - len(entries))
    headline = "E tem mais!" if extra else "Confira as novidades"
    font = _fit(draw, headline, VIDEO_W - 80, 56, min_size=30)
    _center_text(draw, headline, 238, font, _TEXT)
    sub = (f"+ {extra} outras novidades além destas"
           if extra else _count_text(kind, new_count))
    _center_text(draw, sub, 322, _font(31, bold=False),
                 _ACCENT_LIGHT)
    _draw_grid(img, entries[:9], (48, 410, VIDEO_W - 48, 1120),
               title_size=19)
    _center_text(draw, date_label, 1168, _font(28, bold=False),
                 _MUTED)
    frames.append((img.convert("RGB"), OUTRO_SECONDS))
    return frames


# ---------------- vídeo (FFmpeg por trechos, como o Canal
# de jogos: um trechinho por quadro + concat, sem comando
# gigante) ----------------
def synth_music_wav(path, seconds=16, sample_rate=22050):
    """Trilha eletrônica discreta sintetizada aqui mesmo (sem
    música comercial/direitos): batida, baixo e percussão leve
    em loop para o vídeo de apresentação."""
    rng = random.Random(20261214)
    bpm = 122
    beat = sample_rate * 60 // bpm
    step = beat // 2
    total = int(seconds * sample_rate)
    bass_notes = [55.0, 0, 55.0, 0, 65.41, 0, 55.0, 0,
                  49.0, 0, 49.0, 0, 73.42, 0, 82.41, 0]
    frames = bytearray()
    for i in range(total):
        step_idx = (i // step) % 16
        step_pos = (i % step) / step
        beat_pos = (i % beat) / beat
        sample = 0.0
        # Bumbo nos tempos.
        if i % beat < beat // 2:
            freq = 110 - 55 * beat_pos
            sample += 0.55 * math.sin(
                2 * math.pi * freq * (i % beat) / sample_rate) \
                * math.exp(-6 * beat_pos)
        # Chimbal no contratempo.
        if step_idx % 2 == 1:
            sample += 0.10 * (rng.random() * 2 - 1) \
                * math.exp(-18 * step_pos)
        # Baixo.
        note = bass_notes[step_idx]
        if note:
            sample += 0.30 * math.sin(
                2 * math.pi * note * (i % step) / sample_rate) \
                * math.exp(-2.4 * step_pos)
            sample += 0.10 * math.sin(
                4 * math.pi * note * (i % step) / sample_rate) \
                * math.exp(-3.2 * step_pos)
        sample = math.tanh(sample * 1.1)
        edge = min(1.0, i / (sample_rate * 0.2),
                   (total - i) / (sample_rate * 0.2))
        value = int(max(-1.0, min(1.0, sample * edge)) * 32767)
        frames += struct.pack("<h", value)
    with wave.open(path, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(sample_rate)
        wav.writeframes(bytes(frames))
    return path


def generate_video_file(frames, out_path, abort_cb=None,
                        progress_cb=None):
    """Gera o MP4 (H.264 + AAC) a partir dos quadros desenhados.
    Devolve {duration_seconds, segments, size_bytes}."""
    ffmpeg = canal_jg.find_ffmpeg()
    if not ffmpeg:
        raise PromoError(
            "FFmpeg não encontrado no servidor — sem ele não dá "
            "para gerar o vídeo das novidades.")
    duration = round(sum(seconds for _img, seconds in frames), 2)
    os.makedirs(os.path.dirname(out_path) or ".", exist_ok=True)
    tmp_dir = tempfile.mkdtemp(prefix="promo-novidades-")
    deadline = time.time() + max(180, duration * 20)
    try:
        music_path = os.path.join(tmp_dir, "musica.wav")
        synth_music_wav(music_path)
        part_paths = []
        for idx, (image, seconds) in enumerate(frames):
            if abort_cb and abort_cb():
                raise canal_jg.VideoAborted(
                    "Geração do vídeo abortada.")
            image_path = os.path.join(tmp_dir, f"quadro{idx:04d}.png")
            image.convert("RGB").save(image_path)
            part = os.path.join(tmp_dir, f"parte{idx:04d}.mp4")
            fade_out = max(0.0, seconds - 0.3)
            cmd = [ffmpeg, "-y", "-v", "error",
                   "-loop", "1", "-t", str(seconds),
                   "-i", image_path,
                   "-vf", f"fps={FPS},fade=t=in:st=0:d=0.25,"
                          f"fade=t=out:st={fade_out:.2f}:d=0.3,"
                          "format=yuv420p",
                   "-an", "-c:v", "libx264", "-preset", "veryfast",
                   "-crf", "23", "-pix_fmt", "yuv420p", "-r",
                   str(FPS), "-video_track_timescale", "12800",
                   "-t", str(seconds), part]
            canal_jg._run_ffmpeg(cmd, abort_cb, deadline,
                                 tmp_out=part)
            if not os.path.exists(part) \
                    or os.path.getsize(part) < 1000:
                raise PromoError(
                    "O FFmpeg não conseguiu gerar uma das partes "
                    "do vídeo das novidades.")
            part_paths.append(part)
            if progress_cb:
                progress_cb(idx + 1, len(frames))
        list_path = os.path.join(tmp_dir, "partes.txt")
        with open(list_path, "w", encoding="utf-8") as f:
            for part in part_paths:
                f.write(f"file '{part}'\n")
        fade_start = max(0.0, duration - 1.2)
        audio_filter = (
            f"atrim=0:{duration},asetpts=N/SR/TB,volume=0.5,"
            f"afade=t=in:st=0:d=0.6,"
            f"afade=t=out:st={fade_start:.2f}:d=1.2,"
            "aformat=sample_fmts=fltp:channel_layouts=stereo")
        tmp_out = out_path + ".gerando.mp4"
        cmd = [ffmpeg, "-y", "-v", "error",
               "-f", "concat", "-safe", "0", "-i", list_path,
               "-stream_loop", "-1", "-i", music_path,
               "-map", "0:v", "-map", "1:a", "-af", audio_filter,
               "-c:v", "copy",
               "-c:a", "aac", "-b:a", "96k", "-ar", "44100",
               "-movflags", "+faststart", "-t", str(duration),
               tmp_out]
        canal_jg._run_ffmpeg(cmd, abort_cb, deadline,
                             tmp_out=tmp_out)
        if not os.path.exists(tmp_out) \
                or os.path.getsize(tmp_out) < 10000:
            _remove_quiet(tmp_out)
            raise PromoError(
                "O FFmpeg não conseguiu gerar o vídeo das "
                "novidades: arquivo final vazio ou incompleto.")
        os.replace(tmp_out, out_path)
        return {"duration_seconds": duration,
                "segments": len(frames),
                "size_bytes": os.path.getsize(out_path)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


# ---------------- geração completa ----------------
def generate_files(data_dir, panel_id, kind, items, new_count,
                   banner_enabled, video_enabled, logo_img=None,
                   download_fn=None, progress_cb=None,
                   abort_cb=None, sync_job_id="", now=None):
    """Gera o banner e/ou o vídeo das novidades daquele tipo e
    devolve a entrada do histórico (ainda não registrada — quem
    chama registra com record_generation, que aplica a
    retenção). Se um dos dois falhar e o outro der certo, a
    entrada vem com o que deu certo e o aviso do que falhou;
    se nada der certo, levanta PromoError sem deixar arquivo
    pela metade."""
    if kind not in KINDS:
        raise PromoError("Tipo inválido (movie ou series).")
    selected = select_items(items)
    if not selected or not new_count:
        raise PromoError(
            "Sem novidade nesta sincronia: nenhum banner ou "
            "vídeo foi gerado.")
    if not banner_enabled and not video_enabled:
        raise PromoError(
            "Banner e vídeo das novidades estão desligados "
            f"para {LABELS[kind].lower()}.")
    now = now or datetime.now(ZoneInfo("America/Sao_Paulo"))
    date_label = now.strftime("%d/%m/%Y")
    gen_id = secrets.token_hex(8)
    folder = kind_dir(data_dir, panel_id, kind)
    os.makedirs(folder, exist_ok=True)

    def _progress(phase, done=0, total=0):
        if progress_cb:
            progress_cb({"phase": phase, "processed": done,
                         "total": total})

    _progress("baixando_capas", 0, len(selected))
    entries, cover_failures = fetch_covers(
        selected, download_fn=download_fn,
        progress_cb=lambda done, total: _progress(
            "baixando_capas", done, total))
    if abort_cb and abort_cb():
        raise canal_jg.VideoAborted("Geração abortada.")

    entry = {
        "id": gen_id,
        "created_at": now.strftime("%d/%m/%Y %H:%M"),
        "date_label": date_label,
        "sync_job_id": sync_job_id or "",
        "new_count": int(new_count),
        "shown_count": len(selected),
        "titles": [it["name"] for it in selected],
        "banner": None,
        "video": None,
        "warning": "",
    }
    warnings = []
    if cover_failures:
        warnings.append(
            f"{cover_failures} capa(s) não puderam ser baixadas "
            "e entraram desenhadas com o título.")
    if banner_enabled:
        try:
            _progress("gerando_banner")
            banner = render_banner(kind, entries, new_count,
                                   date_label, logo_img=logo_img)
            name = f"{gen_id}-banner.jpg"
            path = os.path.join(folder, name)
            tmp = path + f".tmp{secrets.token_hex(3)}"
            banner.save(tmp, "JPEG", quality=90)
            os.replace(tmp, path)
            entry["banner"] = {"file": name,
                               "size": os.path.getsize(path)}
        except canal_jg.VideoAborted:
            raise
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                f"O banner não pôde ser gerado ({exc}).")
    if video_enabled:
        try:
            _progress("gerando_video", 0, len(entries) + 2)
            frames = render_video_frames(
                kind, entries, new_count, date_label,
                logo_img=logo_img)
            name = f"{gen_id}-video.mp4"
            path = os.path.join(folder, name)
            result = generate_video_file(
                frames, path, abort_cb=abort_cb,
                progress_cb=lambda done, total: _progress(
                    "gerando_video", done, total))
            entry["video"] = {
                "file": name, "size": result["size_bytes"],
                "duration": result["duration_seconds"]}
        except canal_jg.VideoAborted:
            # Abortado: não deixa arquivo parcial nem entrada.
            if entry["banner"]:
                _remove_quiet(os.path.join(
                    folder, entry["banner"]["file"]))
            raise
        except Exception as exc:  # noqa: BLE001
            warnings.append(
                f"O vídeo não pôde ser gerado ({exc}).")
    if not entry["banner"] and not entry["video"]:
        raise PromoError(
            "Não foi possível gerar o material das novidades: "
            + " ".join(warnings))
    entry["warning"] = " ".join(warnings)[:300]
    _progress("concluido", len(selected), len(selected))
    return entry
