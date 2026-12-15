"""Logo do cliente nas capas de filmes e séries (parte da sincronia).

A configuração é separada por tipo: na tela de sincronia de Filmes
o cliente envia a logo dos filmes e escolhe canto, tamanho
(% da largura da capa), fundo colorido opcional e liga/desliga só
dos filmes; na tela de Séries, tudo isso só das séries, sem uma
tela interferir na outra. Com a função ligada naquele tipo:

- filme/série NOVO que entra na sincronia entra numa fila e, logo
  depois que a sincronia termina, um trabalho em segundo plano gera
  a capa personalizada e troca a capa no XUI (a sincronia em si
  nunca espera download/composição de capa — numa sincronia do zero
  são dezenas de milhares de capas);
- o botão "Refazer capas" faz o mesmo com o que já está no banco,
  em segundo plano, com progresso e aborto.

As capas geradas ficam na máquina do CLIENTE, onde está o XUI
dele (decisão do Alan: se a nossa máquina cai, o cliente não pode
ficar sem as capas). A composição é feita aqui, mas o arquivo
final é enviado via SSH (o acesso já configurado no painel) para
uma subpasta nova ``alpsync-capas/<código>-<token>/`` dentro da
pasta que o Nginx do XUI JÁ serve — descoberta somente leitura
(processo do Nginx + ``nginx -T``) e comprovada com um arquivo de
prova buscado pelo domínio do servidor antes de qualquer capa ser
trocada. Nenhum arquivo de configuração do Nginx do cliente é
editado e nenhum serviço dele é reiniciado. A URL da capa é no
domínio/IP do servidor do cliente:
``<domínio>/alpsync-capas/<código>-<token>/<chave>.jpg``.
Sem SSH ou sem domínio configurados, a sincronia segue normal sem
logo e a tela avisa; nada é aplicado até configurar.

A chave é o hash de (capa original + logo + configuração visual):
mesma capa com a mesma logo/configuração nunca é baixada, gerada
nem enviada de novo (cache = arquivo já existente na máquina do
cliente + registro da assinatura), e mudar logo/posição/tamanho/
fundo gera chave nova sem apagar a anterior. Resultado em 600x900
(proporção 2:3 de pôster, a mesma referência do concorrente e do
TMDB): capa original é recortada no centro para 2:3 antes de
receber a logo. Capas geradas na nossa máquina pela versão
anterior continuam servidas no endereço antigo (legado) e migram
para a máquina do cliente no próximo Refazer, sem capa quebrada.

Isolamento absoluto: configuração, logo, fila e registro da capa
original são sempre escopados por panel_id, e a pasta no servidor
do cliente leva código+token do painel. A URL original de cada
item fica registrada antes da troca, então "Voltar capas originais"
desfaz sem perder nada. Item cuja capa atual já é uma gerada nossa
sem registro da original nunca é refeito a partir da gerada (não
empilha logo sobre logo).
"""
import hashlib
import io
import ipaddress
import json
import os
import re
import secrets
import shlex
import socket
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed

from PIL import Image, ImageDraw, ImageFont, ImageOps

from .. import config as app_config
from .. import models

SETTING_KEY = "cover_logo_config"
KINDS = ("movie", "series")
COVER_W, COVER_H = 600, 900
POSITIONS = ("top-left", "top-right", "bottom-left", "bottom-right")
POSITION_LABELS = {
    "top-left": "Superior esquerdo",
    "top-right": "Superior direito",
    "bottom-left": "Inferior esquerdo",
    "bottom-right": "Inferior direito",
}
MAX_LOGO_BYTES = 2 * 1024 * 1024
MAX_LOGO_DIM = 4000
MIN_LOGO_DIM = 16
MAX_COVER_BYTES = 10 * 1024 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{20,64}$")
_KEY_RE = re.compile(r"^[a-f0-9]{32}$")
_COLOR_RE = re.compile(r"^#[0-9a-fA-F]{6}$")
_PNG_MAGIC = b"\x89PNG\r\n\x1a\n"

# Trava contra imagem-bomba no upload e nas capas baixadas.
Image.MAX_IMAGE_PIXELS = 40_000_000


def _clamp_int(value, default, lo, hi):
    try:
        return max(lo, min(hi, int(round(float(value)))))
    except (TypeError, ValueError):
        return default


def clean_server_url(value):
    """Domínio/IP do servidor do cliente onde as capas ficam:
    só ``http(s)://host[:porta]``, sem caminho. Inválido vira ""
    (a tela valida e explica antes de salvar)."""
    value = str(value or "").strip().rstrip("/")
    if not value:
        return ""
    if "://" not in value:
        value = "http://" + value
    try:
        parsed = urllib.parse.urlparse(value)
        port = parsed.port
    except Exception:
        return ""
    if parsed.scheme not in ("http", "https") or not parsed.hostname \
            or parsed.username or parsed.password \
            or parsed.path not in ("", "/") or parsed.query \
            or parsed.fragment:
        return ""
    host = parsed.hostname
    if ":" in host:  # IPv6
        host = f"[{host}]"
    return f"{parsed.scheme}://{host}" + (f":{port}" if port else "")


def clean_kind_config(raw, enabled=None):
    """Configuração de UM tipo (movie ou series) validada, com
    padrões seguros: liga/desliga, logo, canto, tamanho e fundo
    próprios daquele tipo."""
    cfg = raw if isinstance(raw, dict) else {}
    position = cfg.get("position")
    if position not in POSITIONS:
        position = "bottom-right"
    color = str(cfg.get("bg_color") or "#000000").strip()
    if not _COLOR_RE.match(color):
        color = "#000000"
    logo_hash = str(cfg.get("logo_hash") or "")
    if not re.match(r"^[a-f0-9]{16,64}$", logo_hash):
        logo_hash = ""
    if enabled is None:
        enabled = cfg.get("enabled")
    return {
        "enabled": bool(enabled),
        "server_url": clean_server_url(cfg.get("server_url")),
        "position": position,
        "size_percent": _clamp_int(cfg.get("size_percent"), 25, 5, 60),
        "bg_enabled": bool(cfg.get("bg_enabled")),
        "bg_color": color.lower(),
        "bg_opacity": _clamp_int(cfg.get("bg_opacity"), 85, 10, 100),
        "logo_hash": logo_hash,
        "logo_width": _clamp_int(cfg.get("logo_width"), 0, 0, MAX_LOGO_DIM),
        "logo_height": _clamp_int(cfg.get("logo_height"), 0, 0, MAX_LOGO_DIM),
    }


def clean_config(raw):
    """Configuração do painel validada: uma configuração separada
    por tipo (``movie``/``series``) + o token do endereço das capas
    (gerado uma vez e mantido: endereço estável e não adivinhável
    por painel, o mesmo para os dois tipos para não quebrar as
    capas já geradas).

    Migração sem perda: a configuração antiga compartilhada (campos
    soltos no topo, com ``enabled_movie``/``enabled_series``) vira a
    base dos dois tipos — logo, canto, tamanho e fundo que já
    estavam salvos passam a valer nos dois, cada um com o seu
    liga/desliga antigo — e a partir daí cada tipo segue sozinho."""
    cfg = raw if isinstance(raw, dict) else {}
    token = str(cfg.get("token") or "")
    if not _TOKEN_RE.match(token):
        token = secrets.token_urlsafe(24)
    out = {"token": token}
    for kind in KINDS:
        sub = cfg.get(kind)
        if isinstance(sub, dict):
            out[kind] = clean_kind_config(sub)
        else:
            # Formato antigo compartilhado (ou tipo ainda sem
            # configuração própria): herda os campos do topo.
            out[kind] = clean_kind_config(
                cfg, enabled=cfg.get(f"enabled_{kind}",
                                      cfg.get("enabled")))
    return out


def kind_config(cfg, kind):
    """Configuração de um tipo pronta para uso (com o token do
    painel). Aceita também uma configuração já de um tipo só."""
    if kind not in KINDS:
        raise ValueError("Tipo inválido (movie ou series).")
    cfg = cfg if isinstance(cfg, dict) else {}
    if isinstance(cfg.get("movie"), dict) \
            or isinstance(cfg.get("series"), dict) \
            or "enabled_movie" in cfg or "enabled_series" in cfg:
        # Configuração do painel (nova, por tipo, ou antiga
        # compartilhada): extrai só o tipo pedido.
        full = clean_config(cfg)
        return {**full[kind], "token": full["token"], "kind": kind}
    # Já é a configuração de um tipo (ex.: vinda da tela/prévia).
    return {**clean_kind_config(cfg), "token": cfg.get("token") or "",
            "kind": kind}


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


def public_config(cfg, kind=None):
    """O que a tela pode ver: sem o token do endereço das capas.
    Com ``kind``, só a configuração daquele tipo (é o que cada tela
    de sincronia mostra); sem, as duas separadas."""
    if kind in KINDS:
        one = kind_config(cfg, kind)
        out = {k: v for k, v in one.items() if k != "token"}
        out["has_logo"] = bool(one.get("logo_hash"))
        out["position_labels"] = POSITION_LABELS
        return out
    return {k: public_config(cfg, k) for k in KINDS}


def enabled_for(cfg, kind):
    if kind not in KINDS:
        return False
    return bool(kind_config(cfg, kind).get("enabled"))


def config_signature(cfg):
    """Assinatura da configuração que afeta o desenho da capa."""
    raw = "|".join([
        cfg.get("logo_hash") or "", cfg.get("position") or "",
        str(cfg.get("size_percent")), str(bool(cfg.get("bg_enabled"))),
        cfg.get("bg_color") or "", str(cfg.get("bg_opacity")),
        f"{COVER_W}x{COVER_H}"])
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


# ---------------- logo enviada pelo cliente ----------------
def panel_dir(data_dir, panel_id):
    return os.path.join(data_dir, "cover-logos", str(int(panel_id)))


def logo_path(data_dir, panel_id, logo_hash):
    return os.path.join(panel_dir(data_dir, panel_id),
                        f"logo-{logo_hash}.png")


def validate_logo_bytes(data):
    """Valida o upload e devolve (png_normalizado, largura, altura,
    hash). Só PNG transparente, até 2 MB, dimensões sãs. A imagem é
    decodificada e regravada (metadados fora, nada do arquivo
    enviado é executado nem servido como veio)."""
    if not data:
        raise ValueError("Nenhum arquivo recebido. Escolha a logo em PNG.")
    if len(data) > MAX_LOGO_BYTES:
        raise ValueError("A logo passa de 2 MB. Envie um PNG menor.")
    if not data.startswith(_PNG_MAGIC):
        raise ValueError("A logo precisa ser um arquivo PNG com fundo "
                         "transparente.")
    try:
        img = Image.open(io.BytesIO(data))
        img.verify()
        img = Image.open(io.BytesIO(data))
        img.load()
    except Exception:
        raise ValueError("Não consegui ler esse PNG. Confira se o "
                         "arquivo não está corrompido e tente de novo.")
    if img.format != "PNG":
        raise ValueError("A logo precisa ser um arquivo PNG com fundo "
                         "transparente.")
    w, h = img.size
    if w < MIN_LOGO_DIM or h < MIN_LOGO_DIM:
        raise ValueError(f"A logo é pequena demais ({w}x{h}). Use pelo "
                         f"menos {MIN_LOGO_DIM}x{MIN_LOGO_DIM} pixels.")
    if w > MAX_LOGO_DIM or h > MAX_LOGO_DIM:
        raise ValueError(f"A logo é grande demais ({w}x{h}). O máximo "
                         f"é {MAX_LOGO_DIM}x{MAX_LOGO_DIM} pixels.")
    if img.mode not in ("RGBA", "LA") and "transparency" not in img.info:
        raise ValueError("Esse PNG não tem fundo transparente. Envie a "
                         "logo em PNG com fundo transparente (sem o "
                         "retângulo branco/preto atrás).")
    rgba = img.convert("RGBA")
    if rgba.getchannel("A").getextrema()[0] == 255:
        raise ValueError("Esse PNG não tem fundo transparente. Envie a "
                         "logo em PNG com fundo transparente (sem o "
                         "retângulo branco/preto atrás).")
    out = io.BytesIO()
    rgba.save(out, "PNG", optimize=True)
    png = out.getvalue()
    return png, w, h, hashlib.sha256(png).hexdigest()[:32]


def store_logo(data_dir, panel_id, png_bytes, logo_hash):
    path = logo_path(data_dir, panel_id, logo_hash)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + f".tmp{secrets.token_hex(4)}"
    with open(tmp, "wb") as f:
        f.write(png_bytes)
    os.replace(tmp, path)
    return path


def load_logo_image(data_dir, panel_id, cfg):
    if not cfg.get("logo_hash"):
        return None
    path = logo_path(data_dir, panel_id, cfg["logo_hash"])
    if not os.path.exists(path):
        return None
    with Image.open(path) as img:
        return img.convert("RGBA")


# ---------------- composição da capa ----------------
def _fit_cover(img):
    """Recorta no centro para 2:3 e redimensiona para 600x900."""
    img = ImageOps.exif_transpose(img).convert("RGB")
    return ImageOps.fit(img, (COVER_W, COVER_H),
                        method=Image.LANCZOS)


def compose_cover(original_img, logo_img, cfg):
    """Capa 600x900 com a logo no canto escolhido. Tamanho = % da
    largura da capa (sobre a logo sem as bordas transparentes)."""
    cover = _fit_cover(original_img).convert("RGBA")
    if logo_img is None:
        return cover.convert("RGB")
    logo = logo_img.convert("RGBA")
    bbox = logo.getchannel("A").getbbox()
    if bbox:
        logo = logo.crop(bbox)
    target_w = max(8, int(COVER_W * cfg["size_percent"] / 100))
    scale = target_w / logo.width
    target_h = max(1, int(round(logo.height * scale)))
    # Logo muito alta não pode tomar a capa inteira.
    max_h = int(COVER_H * 0.4)
    if target_h > max_h:
        scale = max_h / target_h
        target_w = max(8, int(round(target_w * scale)))
        target_h = max_h
    logo = logo.resize((target_w, target_h), Image.LANCZOS)
    margin = 18
    pos = cfg["position"]
    x = margin if pos.endswith("left") else COVER_W - margin - target_w
    y = margin if pos.startswith("top") else COVER_H - margin - target_h
    if cfg.get("bg_enabled"):
        pad = 10
        r = int(cfg["bg_color"][1:3], 16)
        g = int(cfg["bg_color"][3:5], 16)
        b = int(cfg["bg_color"][5:7], 16)
        alpha = int(255 * cfg["bg_opacity"] / 100)
        overlay = Image.new("RGBA", (COVER_W, COVER_H), (0, 0, 0, 0))
        draw = ImageDraw.Draw(overlay)
        draw.rounded_rectangle(
            [x - pad, y - pad, x + target_w + pad, y + target_h + pad],
            radius=14, fill=(r, g, b, alpha))
        cover = Image.alpha_composite(cover, overlay)
    cover.alpha_composite(logo, (x, y))
    return cover.convert("RGB")


def sample_cover():
    """Capa de exemplo da prévia (desenhada, sem baixar nada)."""
    img = Image.new("RGB", (COVER_W, COVER_H), (24, 32, 54))
    draw = ImageDraw.Draw(img)
    for i in range(COVER_H):
        t = i / COVER_H
        draw.line([(0, i), (COVER_W, i)],
                  fill=(int(24 + 30 * t), int(32 + 20 * t),
                        int(54 + 60 * (1 - t))))
    draw.ellipse([COVER_W // 2 - 130, 210, COVER_W // 2 + 130, 470],
                 outline=(255, 255, 255), width=6)
    draw.polygon([(COVER_W // 2 - 45, 270), (COVER_W // 2 - 45, 410),
                  (COVER_W // 2 + 75, 340)], fill=(255, 255, 255))
    font = None
    for cand in ("/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
                 "/usr/share/fonts/truetype/liberation/"
                 "LiberationSans-Bold.ttf"):
        if os.path.exists(cand):
            try:
                font = ImageFont.truetype(cand, 44)
                break
            except Exception:
                font = None
    text = "Capa de exemplo"
    if font:
        box = draw.textbbox((0, 0), text, font=font)
        draw.text(((COVER_W - (box[2] - box[0])) / 2, 540), text,
                  font=font, fill=(255, 255, 255))
    else:
        draw.text((COVER_W // 2 - 60, 540), text, fill=(255, 255, 255))
    return img


def preview_jpeg(data_dir, panel_id, cfg):
    logo = load_logo_image(data_dir, panel_id, cfg)
    img = compose_cover(sample_cover(), logo, cfg)
    out = io.BytesIO()
    img.save(out, "JPEG", quality=88)
    return out.getvalue()


# ---------------- cache + endereço público ----------------
def cache_key(original_url, cfg):
    raw = f"{original_url}|{config_signature(cfg)}"
    return hashlib.sha256(raw.encode()).hexdigest()[:32]


def cover_file_path(data_dir, panel_id, key):
    return os.path.join(panel_dir(data_dir, panel_id), "covers",
                        f"{key}.jpg")


def _host_is_public(host):
    """Proteção contra baixar endereço interno a partir de uma capa
    cadastrada no XUI/lista: só host público é baixado."""
    host = (host or "").strip().lower()
    if not host or host in ("localhost",):
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except Exception:
        return False
    for info in infos:
        ip = info[4][0]
        try:
            addr = ipaddress.ip_address(ip)
        except ValueError:
            return False
        if (addr.is_private or addr.is_loopback or addr.is_link_local
                or addr.is_multicast or addr.is_reserved
                or addr.is_unspecified):
            return False
    return bool(infos)


class _PublicRedirectHandler(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        host = urllib.parse.urlparse(newurl).hostname
        if not _host_is_public(host):
            raise urllib.error.URLError("redirecionamento bloqueado")
        return super().redirect_request(req, fp, code, msg, headers,
                                        newurl)


def download_cover(url):
    """Baixa a capa original (só http/https público, com limite)."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise ValueError("capa sem link http/https")
    if not _host_is_public(parsed.hostname):
        raise ValueError("capa em endereço não público")
    req = urllib.request.Request(
        url, headers={"User-Agent": "AlpSync/1.0 (capas)",
                      "Accept": "image/*"})
    opener = urllib.request.build_opener(_PublicRedirectHandler())
    with opener.open(req, timeout=20) as resp:
        data = resp.read(MAX_COVER_BYTES + 1)
    if len(data) > MAX_COVER_BYTES:
        raise ValueError("capa original grande demais")
    if not data:
        raise ValueError("capa original vazia")
    return data


# ---------------- capas na máquina do cliente (SSH) ----------------
class CoverStorageError(ValueError):
    """Falha ao guardar a capa no servidor do cliente (SSH, pasta
    sem permissão, domínio que não serve a pasta...). Nunca quebra
    a sincronia: o trabalho de capas para com esta explicação e
    nenhuma capa é trocada no banco."""


class CoverAuthError(CoverStorageError):
    """O SSH respondeu mas recusou a autenticação: a chave do
    painel foi removida da máquina do cliente (revogação) ou a
    senha manual mudou. O painel marca o acesso como revogado e
    avisa; a sincronia segue normal sem logo."""


def cover_folder_rel(panel_code, token):
    """Subpasta nova dentro da pasta que o Nginx do XUI já serve,
    isolada por painel (código + token não adivinhável)."""
    return f"alpsync-capas/{panel_code}-{token}"


def generated_url(panel_code, cfg, key):
    """URL da capa gerada no domínio do servidor do cliente.
    Sem domínio configurado, devolve o endereço legado (nossa
    máquina, versão anterior) só para comparação/migração."""
    server_url = clean_server_url(cfg.get("server_url"))
    if server_url:
        return (f"{server_url}/"
                f"{cover_folder_rel(panel_code, cfg['token'])}/"
                f"{key}.jpg")
    return (f"{app_config.PUBLIC_BASE_URL}/capas/{panel_code}/"
            f"{cfg['token']}/{key}.jpg")


def is_generated_url(url):
    """Capa já personalizada por nós (no servidor do cliente ou no
    endereço legado da nossa máquina): nunca gerar logo sobre ela
    sem o registro da original."""
    try:
        path = urllib.parse.urlparse(url or "").path
    except Exception:
        return False
    return path.endswith(".jpg") and ("/alpsync-capas/" in path
                                      or "/capas/" in path)


def is_legacy_generated_url(url):
    try:
        path = urllib.parse.urlparse(url or "").path
    except Exception:
        return False
    return "/capas/" in path and "/alpsync-capas/" not in path


# --- descoberta somente leitura do que o Nginx do XUI já serve ---
def _nginx_tokens(text):
    tokens, i, n = [], 0, len(text or "")
    while i < n:
        ch = text[i]
        if ch in " \t\r\n":
            i += 1
        elif ch == "#":
            while i < n and text[i] != "\n":
                i += 1
        elif ch in "{};":
            tokens.append(ch)
            i += 1
        elif ch in "\"'":
            j = text.find(ch, i + 1)
            if j < 0:
                j = n
            tokens.append(text[i + 1:j])
            i = j + 1
        else:
            j = i
            while j < n and text[j] not in " \t\r\n{};#":
                j += 1
            tokens.append(text[i:j])
            i = j
    return tokens


def _nginx_tree(tokens):
    """Árvore simples de blocos/diretivas da configuração do Nginx
    (saída do ``nginx -T``, somente leitura)."""
    pos = 0

    def parse():
        nonlocal pos
        nodes = []
        while pos < len(tokens):
            tok = tokens[pos]
            if tok == "}":
                pos += 1
                return nodes
            if tok in ("{", ";"):
                pos += 1
                continue
            name, args = tok, []
            pos += 1
            while pos < len(tokens) and tokens[pos] not in ("{", ";", "}"):
                args.append(tokens[pos])
                pos += 1
            children = None
            if pos < len(tokens) and tokens[pos] == "{":
                pos += 1
                children = parse()
            elif pos < len(tokens) and tokens[pos] == ";":
                pos += 1
            nodes.append({"name": name, "args": args,
                          "children": children})
        return nodes

    return parse()


def parse_nginx_servers(config_text):
    """Servidores (server blocks) da configuração: listen,
    server_name, root e locations com root/alias."""
    servers = []

    def walk(nodes):
        for node in nodes or []:
            if node["name"] == "server" and node["children"] is not None:
                srv = {"listen": [], "server_name": [], "root": "",
                       "locations": []}
                for child in node["children"]:
                    if child["name"] == "listen" and child["args"]:
                        srv["listen"].append(child["args"])
                    elif child["name"] == "server_name":
                        srv["server_name"].extend(child["args"])
                    elif child["name"] == "root" and child["args"]:
                        srv["root"] = child["args"][0]
                    elif child["name"] == "location" \
                            and child["children"] is not None:
                        loc = {"args": child["args"], "root": "",
                               "alias": ""}
                        for sub in child["children"]:
                            if sub["name"] in ("root", "alias") \
                                    and sub["args"]:
                                loc[sub["name"]] = sub["args"][0]
                        srv["locations"].append(loc)
                servers.append(srv)
            elif node["children"]:
                walk(node["children"])

    walk(_nginx_tree(_nginx_tokens(config_text)))
    return servers


def _listen_port_ssl(args):
    port, ssl, default = None, False, False
    for arg in args or []:
        if arg == "ssl":
            ssl = True
        elif arg == "default_server":
            default = True
        else:
            m = re.search(r":(\d+)$", arg) or re.match(r"^(\d+)$", arg)
            if m:
                port = int(m.group(1))
    return port, ssl, default


_UNSAFE_ROOTS = {"/", "/etc", "/usr", "/bin", "/sbin", "/var",
                 "/home", "/root", "/boot", "/proc", "/sys", "/dev"}


def _safe_root(root):
    root = (root or "").strip().rstrip("/")
    if not root.startswith("/") or root in _UNSAFE_ROOTS:
        return ""
    if ".." in root.split("/") or len(root.split("/")) < 3:
        return ""
    return root


def candidate_roots(servers, server_url):
    """Pastas candidatas (já servidas pelo Nginx) em ordem de
    preferência para o domínio/porta configurados: root da
    location ``/`` (ou de location de imagens) e root do server
    que casa com o domínio. Só candidata vira destino depois da
    prova via HTTP — nada é presumido."""
    parsed = urllib.parse.urlparse(server_url or "")
    host = (parsed.hostname or "").lower()
    want_port = parsed.port or (443 if parsed.scheme == "https"
                                 else 80)
    want_ssl = parsed.scheme == "https"
    scored = []
    for idx, srv in enumerate(servers or []):
        score = 0
        names = [n.lower() for n in srv["server_name"]]
        if host and host in names:
            score += 4
        for args in srv["listen"]:
            port, ssl, default = _listen_port_ssl(args)
            if port == want_port:
                score += 4
            if ssl == want_ssl:
                score += 1
            if default:
                score += 1
        roots = []
        for loc in srv["locations"]:
            path = loc["args"][-1] if loc["args"] else ""
            is_root_loc = path == "/"
            is_image_loc = ("jpg" in path or "jpeg" in path
                            or "png" in path) and loc["root"]
            if is_root_loc and (loc["root"] or loc["alias"]):
                roots.append(loc["root"] or loc["alias"])
            elif is_image_loc:
                roots.append(loc["root"])
        if srv["root"]:
            roots.append(srv["root"])
        for root in roots:
            root = _safe_root(root)
            if root:
                scored.append((-score, idx, root))
    out = []
    for _score, _idx, root in sorted(scored):
        if root not in out:
            out.append(root)
    return out


def _fetch_probe(url):
    """Busca o arquivo de prova pelo domínio do cliente (só host
    público, com limite). Devolve os bytes ou levanta."""
    parsed = urllib.parse.urlparse(url or "")
    if parsed.scheme not in ("http", "https"):
        raise CoverStorageError("domínio do servidor inválido")
    if not _host_is_public(parsed.hostname):
        raise CoverStorageError(
            "o domínio/IP do servidor não é público ou não resolve "
            "aqui — confira o domínio configurado")
    req = urllib.request.Request(
        url, headers={"User-Agent": "AlpSync/1.0 (capas)",
                      "Accept": "image/*"})
    opener = urllib.request.build_opener(_PublicRedirectHandler())
    with opener.open(req, timeout=20) as resp:
        if resp.status != 200:
            raise CoverStorageError(
                f"o domínio respondeu HTTP {resp.status} para a "
                "pasta das capas")
        return resp.read(1024 * 1024)


class SshCoverStorage:
    """Capas geradas gravadas via SSH/SFTP na máquina do XUI do
    cliente, numa subpasta nova dentro da pasta que o Nginx dele
    já serve. Não edita configuração do Nginx, não reinicia
    serviço e só usa a pasta depois de provar, com um arquivo de
    prova buscado pelo domínio, que ela é servida de verdade."""

    def __init__(self, host, port, user, password, server_url,
                 panel_code, token, probe_fetcher=None,
                 client_factory=None, private_key_pem=""):
        self.host = (host or "").strip()
        self.port = int(port or 22)
        self.user = (user or "root").strip() or "root"
        self._password = password or ""
        # Chave exclusiva do painel (conexão automática): quando
        # presente, autentica por chave e nenhuma senha SSH é
        # necessária. A privada só vive em memória aqui.
        self._private_key_pem = private_key_pem or ""
        self.server_url = clean_server_url(server_url)
        self.folder_rel = cover_folder_rel(panel_code, token)
        self.base_url = f"{self.server_url}/{self.folder_rel}"
        self.remote_dir = None
        self.served_root = None
        self._probe_fetcher = probe_fetcher or _fetch_probe
        self._client_factory = client_factory
        self._local = threading.local()
        self._clients = []
        self._lock = threading.Lock()

    def url_for(self, key):
        return f"{self.base_url}/{key}.jpg"

    def _connect(self):
        if self._client_factory is not None:
            client = self._client_factory()
        else:
            import paramiko
            client = paramiko.SSHClient()
            client.set_missing_host_key_policy(
                paramiko.AutoAddPolicy())
        auth = {}
        if self._private_key_pem:
            from .ssh_key import load_private_key
            try:
                auth["pkey"] = load_private_key(
                    self._private_key_pem)
            except Exception:
                raise CoverStorageError(
                    "a chave de acesso às capas guardada neste "
                    "painel não pôde ser lida. Rode o comando de "
                    "conexão automática de novo (tela Conexão) "
                    "para reinstalar o acesso. Nenhuma capa foi "
                    "trocada.")
        else:
            auth["password"] = self._password
        try:
            client.connect(self.host, port=self.port,
                           username=self.user, timeout=15,
                           banner_timeout=15, auth_timeout=15,
                           look_for_keys=False, allow_agent=False,
                           **auth)
        except Exception as exc:  # noqa: BLE001
            try:
                client.close()
            except Exception:
                pass
            if exc.__class__.__name__ in (
                    "AuthenticationException",
                    "BadAuthenticationType",
                    "PasswordRequiredException") \
                    or "Authentication failed" in str(exc):
                if self._private_key_pem:
                    raise CoverAuthError(
                        "o servidor do cliente recusou a chave "
                        "de acesso às capas deste painel — ela "
                        "pode ter sido removida da máquina "
                        "(revogação). Rode o comando de conexão "
                        "automática de novo na tela Conexão para "
                        "reinstalar. Nenhuma capa foi trocada e "
                        "a sincronia segue normal sem logo.")
                raise CoverAuthError(
                    "o servidor do cliente recusou a senha SSH "
                    "configurada na tela Conexão. Confira o "
                    "Acesso SSH. Nenhuma capa foi trocada e a "
                    "sincronia segue normal sem logo.")
            raise CoverStorageError(
                "não consegui conectar via SSH no servidor do "
                f"cliente ({self.host}): {exc}. Confira se a "
                "máquina está no ar e o acesso na tela Conexão. "
                "Nenhuma capa foi trocada.")
        with self._lock:
            self._clients.append(client)
        return client

    def _sftp(self):
        sftp = getattr(self._local, "sftp", None)
        if sftp is None:
            client = self._connect()
            try:
                sftp = client.open_sftp()
            except Exception as exc:  # noqa: BLE001
                raise CoverStorageError(
                    "não consegui abrir SFTP no servidor do "
                    f"cliente: {exc}. Nenhuma capa foi trocada.")
            self._local.sftp = sftp
        return sftp

    @staticmethod
    def _exec(client, command, timeout=30):
        _stdin, stdout, stderr = client.exec_command(
            command, timeout=timeout)
        out = stdout.read().decode(errors="replace")
        err = stderr.read().decode(errors="replace")
        code = stdout.channel.recv_exit_status()
        return code, out, err

    def _read_remote_text(self, client, path):
        """Lê um arquivo de texto do cliente (somente leitura,
        com limite). Devolve "" se não der."""
        if not re.match(r"^/[A-Za-z0-9/._+@-]+$", path or ""):
            return ""
        code, out, _err = self._exec(
            client, f"head -c 524288 -- {shlex.quote(path)} "
                    "2>/dev/null")
        return out if code == 0 else ""

    def _expand_nginx_includes(self, client, text, base_dirs,
                               seen=None, depth=0):
        """Expande ``include`` da configuração lendo os arquivos
        incluídos (somente leitura), como o ``nginx -T`` faria.
        Necessário porque o Nginx de algumas instalações XUI
        quebra (segfault) ao responder ``-T``/``-t`` — conferido
        no XUI real em 2026-12-14: o binário morre e a
        configuração mora em conf/nginx.conf com includes de
        ports/*.conf, codes/*.conf etc. Caminhos relativos são
        tentados ao lado do arquivo atual, na pasta conf e no
        prefixo. Limites de arquivos/profundidade contra loop."""
        seen = seen if seen is not None else set()
        if depth > 6 or len(seen) > 60:
            return text

        def _resolve(pattern):
            if pattern.startswith("/"):
                candidates = [pattern]
            else:
                candidates = [d.rstrip("/") + "/" + pattern
                              for d in base_dirs if d]
            for cand in candidates:
                if "*" in cand or "?" in cand:
                    if not re.match(r"^/[A-Za-z0-9/._+@*?-]+$",
                                    cand):
                        continue
                    _c, listing, _e = self._exec(
                        client, f"ls -1 -- {cand} 2>/dev/null")
                    files = [ln.strip() for ln in
                             listing.splitlines() if ln.strip()]
                    if files:
                        return files
                else:
                    body = self._read_remote_text(client, cand)
                    if body:
                        return [(cand, body)]
            return []

        def _sub(match):
            pattern = match.group(1).strip().strip("\"'")
            # Arquivos de apoio sem server/root: não precisam
            # entrar (mime.types, fastcgi_params, uwsgi_params).
            if os.path.basename(pattern) in (
                    "mime.types", "fastcgi_params", "fastcgi.conf",
                    "uwsgi_params", "scgi_params", "koi-utf",
                    "koi-win", "win-utf"):
                return ""
            chunks = []
            for item in _resolve(pattern):
                if isinstance(item, tuple):
                    path, body = item
                else:
                    path, body = item, self._read_remote_text(
                        client, item)
                if not body or path in seen:
                    continue
                seen.add(path)
                sub_bases = [os.path.dirname(path)] + list(base_dirs)
                chunks.append(self._expand_nginx_includes(
                    client, body, sub_bases, seen, depth + 1))
            return "\n".join(chunks)

        return re.sub(r"include\s+([^;\s]+)\s*;", _sub, text)

    def _nginx_config_from_files(self, client, binary, conf,
                                 prefix):
        """Plano B somente leitura: lê o nginx.conf direto do
        disco e expande os includes, sem executar o binário do
        Nginx do cliente (que pode quebrar no ``-T``)."""
        candidates = []
        if conf:
            candidates.append(conf if conf.startswith("/")
                              else (prefix.rstrip("/") + "/" + conf
                                    if prefix else ""))
        if prefix:
            candidates.append(prefix.rstrip("/") + "/conf/nginx.conf")
            candidates.append(prefix.rstrip("/") + "/nginx.conf")
        if binary and "/" in binary:
            bindir = os.path.dirname(binary)
            candidates.append(bindir + "/../conf/nginx.conf")
            candidates.append(bindir + "/../nginx.conf")
        candidates += ["/home/xui/bin/nginx/conf/nginx.conf",
                       "/home/xuione/bin/nginx/conf/nginx.conf",
                       "/usr/local/nginx/conf/nginx.conf",
                       "/etc/nginx/nginx.conf"]
        for cand in candidates:
            if not cand:
                continue
            cand = os.path.normpath(cand)
            body = self._read_remote_text(client, cand)
            if not body or "server" not in body:
                continue
            conf_dir = os.path.dirname(cand)
            bases = [conf_dir, prefix,
                     (prefix.rstrip("/") + "/conf") if prefix else ""]
            text = self._expand_nginx_includes(
                client, body, [b for b in bases if b], {cand})
            if "server" in text and "root" in text:
                return text
        return ""

    def _nginx_config_text(self, client):
        """Somente leitura: acha o processo do Nginx e lê a
        configuração efetiva com ``nginx -T`` (não altera nem
        reinicia nada). Se o binário do cliente não responder ao
        ``-T`` (o Nginx de instalações XUI reais quebra com
        segfault), lê os arquivos de configuração direto do
        disco, expandindo os includes — também somente leitura."""
        _code, ps_out, _err = self._exec(
            client, "ps -eo args 2>/dev/null | grep -i nginx "
                    "| grep -v grep | head -20")
        binary, conf, prefix = "", "", ""
        for line in ps_out.splitlines():
            try:
                parts = shlex.split(line.strip())
            except Exception:
                continue
            # "nginx: master process /caminho/nginx -c conf ..."
            if parts[:2] == ["nginx:", "master"] and len(parts) > 3:
                parts = parts[3:]
            if not parts or "nginx" not in os.path.basename(parts[0]):
                continue
            # O XUI roda um segundo Nginx de RTMP ao lado do
            # principal: o das capas é o principal (basename
            # "nginx"), nunca o "nginx_rtmp".
            if os.path.basename(parts[0]) != "nginx" and binary:
                continue
            binary = parts[0] if "/" in parts[0] else ""
            for i, part in enumerate(parts):
                if part == "-c" and i + 1 < len(parts):
                    conf = parts[i + 1]
                elif part == "-p" and i + 1 < len(parts):
                    prefix = parts[i + 1]
            if binary and os.path.basename(binary) == "nginx":
                break
        if not binary:
            _c, which, _e = self._exec(
                client, "command -v nginx 2>/dev/null || true")
            binary = which.strip().splitlines()[0] \
                if which.strip() else ""
        if not binary:
            raise CoverStorageError(
                "não encontrei o Nginx rodando no servidor do "
                "cliente para descobrir a pasta de imagens que ele "
                "já serve. Nenhuma capa foi trocada e nada foi "
                "alterado no servidor.")
        if not conf:
            _c, ver, _e = self._exec(
                client, f"{shlex.quote(binary)} -V 2>&1 || true")
            m = re.search(r"--conf-path=(\S+)", ver)
            conf = m.group(1) if m else ""
            m = re.search(r"--prefix=(\S+)", ver)
            prefix = prefix or (m.group(1) if m else "")
        cmd = shlex.quote(binary) + " -T"
        if conf:
            if not conf.startswith("/") and prefix:
                conf = prefix.rstrip("/") + "/" + conf
            cmd += " -c " + shlex.quote(conf)
        if prefix:
            cmd += " -p " + shlex.quote(prefix)
        code, out, err = self._exec(client, cmd + " 2>/dev/null")
        text = out if "server" in out else (out + "\n" + err)
        if code == 0 and "server" in text:
            return text
        # O binário não respondeu ao -T (no XUI real ele quebra
        # com segfault): lê a configuração direto dos arquivos,
        # somente leitura, expandindo os includes.
        text = self._nginx_config_from_files(client, binary, conf,
                                             prefix)
        if text:
            return text
        raise CoverStorageError(
            "não consegui ler a configuração do Nginx do "
            "cliente (somente leitura) para achar a pasta já "
            "servida. Nenhuma capa foi trocada e nada foi "
            "alterado no servidor.")

    @staticmethod
    def _mkdirs(sftp, path):
        parts = [p for p in path.split("/") if p]
        current = ""
        for part in parts:
            current += "/" + part
            try:
                sftp.stat(current)
            except Exception:
                sftp.mkdir(current)
                try:
                    sftp.chmod(current, 0o755)
                except Exception:
                    pass

    def ensure_ready(self, example_jpeg=None):
        """Descobre e PROVA a pasta servida antes de qualquer capa
        ser trocada. Devolve {root, remote_dir, base_url}.

        Com ``example_jpeg`` (teste de publicação), a prova é a
        capa de exemplo com a logo do cliente, gravada com nome
        fixo ``exemplo.jpg`` e MANTIDA na pasta do painel: a tela
        mostra o link direto dessa imagem para o cliente abrir e
        conferir. Sem exemplo, a prova é descartável e removida
        depois de confirmar, como antes."""
        if self.remote_dir:
            info = {"root": self.served_root,
                    "remote_dir": self.remote_dir,
                    "base_url": self.base_url}
            if example_jpeg:
                info["example_url"] = self.put("exemplo",
                                               example_jpeg)
                if self._probe_fetcher(info["example_url"]) \
                        != example_jpeg:
                    raise CoverStorageError(
                        "o domínio respondeu outra coisa para a "
                        "capa de exemplo (domínio/porta errados?)")
            return info
        if not self.host or not (self._password
                                 or self._private_key_pem):
            raise CoverStorageError(
                "acesso às capas não configurado no painel: "
                "rode o comando de conexão automática na tela "
                "Conexão (instala a chave do painel na sua "
                "máquina). A "
                "sincronia segue normal sem logo até "
                "configurar.")
        if not self.server_url:
            raise CoverStorageError(
                "domínio/IP do servidor não configurado no bloco "
                "Logo nas capas. A sincronia segue normal sem logo "
                "até configurar.")
        client = self._connect()
        try:
            config_text = self._nginx_config_text(client)
            roots = candidate_roots(parse_nginx_servers(config_text),
                                    self.server_url)
            if not roots:
                raise CoverStorageError(
                    "não achei, na configuração do Nginx do cliente, "
                    "uma pasta de imagens já servida com segurança "
                    "para guardar as capas. Nada foi alterado no "
                    "servidor e nenhuma capa foi trocada.")
            sftp = client.open_sftp()
            errors = []
            for root in roots:
                remote_dir = f"{root}/{self.folder_rel}"
                probe_name = ("exemplo.jpg" if example_jpeg else
                              f"prova-{secrets.token_hex(6)}.jpg")
                probe_bytes = example_jpeg or _probe_jpeg()
                try:
                    self._mkdirs(sftp, remote_dir)
                    with sftp.open(f"{remote_dir}/{probe_name}",
                                   "wb") as f:
                        f.write(probe_bytes)
                    try:
                        sftp.chmod(f"{remote_dir}/{probe_name}",
                                   0o644)
                    except Exception:
                        pass
                    fetched = self._probe_fetcher(
                        f"{self.base_url}/{probe_name}")
                    if fetched != probe_bytes:
                        raise CoverStorageError(
                            "o domínio respondeu outra coisa para a "
                            "pasta das capas (domínio/porta errados?)")
                except Exception as exc:  # noqa: BLE001
                    errors.append(f"{root}: {exc}")
                    try:
                        sftp.remove(f"{remote_dir}/{probe_name}")
                    except Exception:
                        pass
                    continue
                if not example_jpeg:
                    try:
                        sftp.remove(f"{remote_dir}/{probe_name}")
                    except Exception:
                        pass
                self.served_root = root
                self.remote_dir = remote_dir
                info = {"root": root, "remote_dir": remote_dir,
                        "base_url": self.base_url}
                if example_jpeg:
                    info["example_url"] = \
                        f"{self.base_url}/exemplo.jpg"
                return info
            raise CoverStorageError(
                "não consegui provar uma pasta servida pelo Nginx "
                "do cliente para as capas (sem permissão de "
                "escrita ou domínio que não serve a pasta). "
                "Tentativas: " + " | ".join(errors[:4])
                + ". Nenhuma capa foi trocada e nada foi alterado "
                "na configuração do servidor.")
        finally:
            try:
                client.close()
            except Exception:
                pass
            with self._lock:
                if client in self._clients:
                    self._clients.remove(client)

    def exists(self, key):
        if not self.remote_dir:
            self.ensure_ready()
        try:
            st = self._sftp().stat(f"{self.remote_dir}/{key}.jpg")
            return bool(st and st.st_size)
        except Exception:
            return False

    def put(self, key, jpeg_bytes):
        if not self.remote_dir:
            self.ensure_ready()
        sftp = self._sftp()
        final = f"{self.remote_dir}/{key}.jpg"
        tmp = f"{final}.tmp{secrets.token_hex(4)}"
        try:
            with sftp.open(tmp, "wb") as f:
                f.write(jpeg_bytes)
            try:
                sftp.chmod(tmp, 0o644)
            except Exception:
                pass
            try:
                sftp.rename(tmp, final)
            except Exception:
                try:
                    sftp.remove(final)
                except Exception:
                    pass
                sftp.rename(tmp, final)
        except Exception as exc:  # noqa: BLE001
            try:
                sftp.remove(tmp)
            except Exception:
                pass
            raise CoverStorageError(
                "falha ao gravar a capa no servidor do cliente "
                f"({self.remote_dir}): {exc}")
        return self.url_for(key)

    def close(self):
        with self._lock:
            clients, self._clients = self._clients, []
        for client in clients:
            try:
                client.close()
            except Exception:
                pass
        self._local.sftp = None


def _probe_jpeg():
    out = io.BytesIO()
    Image.new("RGB", (8, 8), (20, 184, 166)).save(out, "JPEG")
    return out.getvalue() + secrets.token_bytes(16)


def ensure_generated(storage, data_dir, panel_id, cfg, original_url,
                     logo_img=None, fetcher=None):
    """Devolve (url_gerada, chave, veio_do_cache). A capa final vai
    para a máquina do cliente (storage); aqui só compõe em memória.
    Cache: arquivo já existente lá = nada é baixado nem enviado."""
    key = cache_key(original_url, cfg)
    url = storage.url_for(key)
    if storage.exists(key):
        return url, key, True
    data = (fetcher or download_cover)(original_url)
    try:
        with Image.open(io.BytesIO(data)) as img:
            img.load()
            original = img.copy()
    except Exception:
        raise ValueError("capa original não é uma imagem válida")
    if logo_img is None:
        logo_img = load_logo_image(data_dir, panel_id, cfg)
    if logo_img is None:
        raise ValueError("logo não encontrada; envie a logo de novo")
    composed = compose_cover(original, logo_img, cfg)
    out = io.BytesIO()
    composed.save(out, "JPEG", quality=85, optimize=True)
    storage.put(key, out.getvalue())
    return url, key, False


# ---------------- registro da original + fila (por painel) ----------------
def _original_dict(row):
    return {"kind": row.kind, "item_id": row.item_id, "name": row.name,
            "original_url": row.original_url,
            "generated_url": row.generated_url,
            "config_sig": row.config_sig,
            "episode_ids": json.loads(row.episode_ids or "[]")}


def originals_map(panel_id, kind=None):
    with models.session() as s:
        q = s.query(models.CoverLogoOriginal).filter_by(panel_id=panel_id)
        if kind:
            q = q.filter_by(kind=kind)
        return {(r.kind, r.item_id): _original_dict(r) for r in q.all()}


def register_originals(panel_id, rows):
    """Guarda a URL original de cada item trocado. Se já havia
    registro, a original NUNCA é sobrescrita pela gerada — só a
    gerada/assinatura atualizam."""
    if not rows:
        return
    with models.session() as s:
        for row in rows:
            existing = (s.query(models.CoverLogoOriginal)
                        .filter_by(panel_id=panel_id, kind=row["kind"],
                                   item_id=row["item_id"]).first())
            if existing is None:
                s.add(models.CoverLogoOriginal(
                    panel_id=panel_id, kind=row["kind"],
                    item_id=row["item_id"], name=row.get("name") or "",
                    original_url=row["original_url"],
                    generated_url=row["generated_url"],
                    config_sig=row["config_sig"],
                    episode_ids=json.dumps(row.get("episode_ids") or [])))
            else:
                existing.generated_url = row["generated_url"]
                existing.config_sig = row["config_sig"]
                if row.get("name"):
                    existing.name = row["name"]
                if row.get("episode_ids"):
                    existing.episode_ids = json.dumps(row["episode_ids"])
        s.commit()


def delete_originals(panel_id, rows):
    if not rows:
        return
    with models.session() as s:
        for row in rows:
            (s.query(models.CoverLogoOriginal)
             .filter_by(panel_id=panel_id, kind=row["kind"],
                        item_id=row["item_id"]).delete())
        s.commit()


def enqueue_pending(panel_id, items):
    """Fila dos itens novos da sincronia (persistida: sobrevive a
    reinício e é drenada pelo trabalho em segundo plano)."""
    items = [it for it in (items or [])
             if it.get("id") and it.get("original_url")
             and it.get("kind") in ("movie", "series")]
    if not items:
        return 0
    n = 0
    with models.session() as s:
        for it in items:
            existing = (s.query(models.CoverLogoPending)
                        .filter_by(panel_id=panel_id, kind=it["kind"],
                                   item_id=int(it["id"])).first())
            if existing is None:
                s.add(models.CoverLogoPending(
                    panel_id=panel_id, kind=it["kind"],
                    item_id=int(it["id"]), name=it.get("name") or "",
                    original_url=it["original_url"],
                    episode_ids=json.dumps(it.get("episode_ids") or [])))
                n += 1
        s.commit()
    return n


def pending_items(panel_id):
    with models.session() as s:
        rows = (s.query(models.CoverLogoPending)
                .filter_by(panel_id=panel_id)
                .order_by(models.CoverLogoPending.id.asc()).all())
        return [{"pending_id": r.id, "kind": r.kind, "id": r.item_id,
                 "name": r.name, "original_url": r.original_url,
                 "episode_ids": json.loads(r.episode_ids or "[]")}
                for r in rows]


def pending_count(panel_id, kind=None):
    with models.session() as s:
        q = s.query(models.CoverLogoPending).filter_by(panel_id=panel_id)
        if kind in KINDS:
            q = q.filter_by(kind=kind)
        return q.count()


def delete_pending(panel_id, pending_ids):
    if not pending_ids:
        return
    with models.session() as s:
        (s.query(models.CoverLogoPending)
         .filter(models.CoverLogoPending.panel_id == panel_id,
                 models.CoverLogoPending.id.in_(list(pending_ids)))
         .delete(synchronize_session=False))
        s.commit()


def applied_count(panel_id, kind=None):
    with models.session() as s:
        q = s.query(models.CoverLogoOriginal).filter_by(panel_id=panel_id)
        if kind in KINDS:
            q = q.filter_by(kind=kind)
        return q.count()


# ---------------- trabalho em segundo plano ----------------
def _movie_props_with_cover(props_text, cover_url):
    """movie_properties com cover_big/movie_image trocados (o resto
    do JSON fica como estava). Sem JSON válido, devolve None."""
    if not props_text:
        return None
    try:
        props = json.loads(props_text)
    except Exception:
        return None
    if not isinstance(props, dict):
        return None
    props["cover_big"] = cover_url
    props["movie_image"] = cover_url
    return json.dumps(props, ensure_ascii=False)


def run_cover_job(db, target, data_dir, panel_id, panel_code, mode,
                  kinds, progress_cb=None, abort_cb=None, fetcher=None,
                  storage=None):
    """Executa um trabalho de capas. mode:
    - "pending": só a fila dos novos da sincronia;
    - "redo": fila + tudo que já está no banco (kinds);
    - "restore": volta as capas originais registradas (kinds).
    progress_cb(summary) é chamado a cada lote; abort_cb() -> bool.
    Devolve o resumo final. Nunca apaga capa original sem registro
    e nunca sobrescreve item cuja geração falhou. Cada tipo usa a
    SUA configuração (logo/canto/tamanho/fundo/liga-desliga): um
    trabalho de filmes não toca nas séries, e vice-versa. As capas
    geradas vão para a máquina do cliente via ``storage`` (um por
    tipo, ou um único para os dois); sem storage/SSH/domínio, o
    trabalho para com explicação e nenhuma capa é trocada —
    voltar originais (restore) não precisa de SSH."""
    cfg_all = load_config(db)
    cfgs = {kind: kind_config(cfg_all, kind) for kind in KINDS}
    sigs = {kind: config_signature(cfgs[kind]) for kind in KINDS}
    if isinstance(storage, dict):
        storages = dict(storage)
    elif storage is not None:
        storages = {kind: storage for kind in KINDS}
    else:
        storages = {}
    summary = {"mode": mode, "kinds": list(kinds), "total": 0,
               "processed": 0, "generated": 0, "from_cache": 0,
               "already": 0, "skipped": 0, "failed": 0, "restored": 0,
               "percent": 0, "phase": "preparando", "examples": [],
               "log": [], "details": []}

    def _progress(phase=None):
        if phase:
            summary["phase"] = phase
        total = summary["total"]
        summary["percent"] = (int(summary["processed"] * 100 / total)
                              if total else 100)
        if progress_cb:
            progress_cb(summary)

    def _example(name, why):
        if len(summary["examples"]) < 20:
            summary["examples"].append(f"{name}: {why}")

    def _aborted():
        return bool(abort_cb and abort_cb())

    if mode == "restore":
        rows = [r for (k, _i), r in originals_map(panel_id).items()
                if k in kinds]
        summary["total"] = len(rows)
        _progress("restaurando")
        batch_movies, batch_series, done_rows = [], [], []

        def _flush_restore():
            if batch_movies:
                props_map = {}
                if hasattr(target, "movie_properties_for"):
                    try:
                        props_map = target.movie_properties_for(
                            [r["id"] for r in batch_movies])
                    except Exception:
                        props_map = {}
                for r in batch_movies:
                    props = _movie_props_with_cover(
                        props_map.get(r["id"]), r["icon"])
                    if props:
                        r["movie_properties"] = props
                target.update_stream_covers(batch_movies)
                batch_movies.clear()
            if batch_series:
                target.update_series_covers(batch_series)
                batch_series.clear()
            if done_rows:
                delete_originals(panel_id, done_rows)
                done_rows.clear()

        for row in rows:
            if _aborted():
                _flush_restore()
                summary["status"] = "aborted"
                _progress("abortado")
                return summary
            if row["kind"] == "movie":
                batch_movies.append({"id": row["item_id"],
                                     "icon": row["original_url"]})
            elif row["episode_ids"]:
                for ep_id in row["episode_ids"]:
                    batch_movies.append({"id": ep_id,
                                         "icon": row["original_url"]})
            else:
                batch_series.append({"id": row["item_id"],
                                     "cover": row["original_url"]})
            done_rows.append(row)
            summary["processed"] += 1
            summary["restored"] += 1
            if summary["processed"] % 100 == 0:
                _flush_restore()
                _progress()
                time.sleep(0.02)
        _flush_restore()
        summary["status"] = "done"
        _progress("concluido")
        return summary

    # Logo de cada tipo envolvido: só exige logo do tipo que está
    # ligado neste trabalho (o outro tipo não interfere).
    logo_imgs = {}
    for kind in kinds:
        if kind not in KINDS or not cfgs[kind].get("enabled"):
            continue
        label = "Filmes" if kind == "movie" else "Séries"
        if not cfgs[kind].get("logo_hash"):
            raise ValueError(f"Envie a logo de {label.lower()} "
                             f"primeiro, na tela de sincronia de "
                             f"{label}.")
        logo_imgs[kind] = load_logo_image(data_dir, panel_id,
                                          cfgs[kind])
        if logo_imgs[kind] is None:
            raise ValueError(f"A logo de {label.lower()} salva não "
                             "foi encontrada. Envie a logo de novo.")

    # Monta a lista de trabalho: fila dos novos + (no redo) o banco.
    work = []
    seen = set()
    for it in pending_items(panel_id):
        if it["kind"] not in kinds:
            continue
        if not enabled_for(cfg_all, it["kind"]):
            continue
        work.append({"kind": it["kind"], "id": it["id"],
                     "name": it.get("name") or "",
                     "cover": it["original_url"],
                     "episode_ids": it.get("episode_ids") or [],
                     "pending_id": it["pending_id"]})
        seen.add((it["kind"], it["id"]))
    if mode == "redo":
        for kind in kinds:
            if not enabled_for(cfg_all, kind):
                continue
            for it in target.cover_items(kind):
                if (kind, it["id"]) in seen:
                    continue
                seen.add((kind, it["id"]))
                work.append({"kind": kind, "id": it["id"],
                             "name": it.get("name") or "",
                             "cover": it.get("cover") or "",
                             "episode_ids": it.get("episode_ids") or [],
                             "pending_id": None})
    summary["total"] = len(work)
    _progress("gerando")
    if not work:
        summary["status"] = "done"
        _progress("concluido")
        return summary

    # Destino na máquina do cliente provado ANTES de gerar ou
    # trocar qualquer capa: sem SSH/domínio/pasta servida, para
    # aqui com explicação (a sincronia nunca é afetada).
    for kind in sorted({it["kind"] for it in work}):
        store = storages.get(kind)
        label = "Filmes" if kind == "movie" else "Séries"
        if store is None:
            raise CoverStorageError(
                f"logo nas capas de {label.lower()} sem destino no "
                "servidor do cliente: rode o comando de conexão "
                "automática na tela Conexão (ou preencha o Acesso "
                "SSH manual) e informe o domínio/IP do servidor "
                "no bloco Logo "
                f"nas capas de {label.lower()}. A sincronia segue "
                "normal sem logo até configurar; nenhuma capa foi "
                "trocada.")
        info = store.ensure_ready()
        summary.setdefault("storage", {})[kind] = info

    originals = originals_map(panel_id)
    # Agrupa por tipo + capa original: mesma capa em vários itens do
    # mesmo tipo gera uma vez só; a mesma capa num filme e numa
    # série gera com a configuração de cada tipo (se as duas forem
    # iguais, o cache em disco reaproveita o arquivo).
    groups = {}
    order = []
    pending_done = []
    for it in work:
        kind_cfg = cfgs[it["kind"]]
        reg = originals.get((it["kind"], it["id"]))
        original = (reg or {}).get("original_url") or it["cover"]
        if reg and reg.get("config_sig") == sigs[it["kind"]] \
                and reg.get("generated_url") == storages[
                    it["kind"]].url_for(cache_key(original, kind_cfg)):
            summary["already"] += 1
            summary["processed"] += 1
            if it.get("pending_id"):
                pending_done.append(it["pending_id"])
            continue
        if not original:
            summary["skipped"] += 1
            summary["processed"] += 1
            _example(it["name"] or str(it["id"]), "sem capa")
            if it.get("pending_id"):
                pending_done.append(it["pending_id"])
            continue
        if is_generated_url(original):
            # Capa atual já é gerada nossa e não há registro da
            # original: não gera logo sobre logo.
            summary["skipped"] += 1
            summary["processed"] += 1
            _example(it["name"] or str(it["id"]),
                     "capa já personalizada sem registro da original")
            if it.get("pending_id"):
                pending_done.append(it["pending_id"])
            continue
        it = {**it, "original_url": original}
        group_key = (it["kind"], original)
        if group_key not in groups:
            groups[group_key] = []
            order.append(group_key)
        groups[group_key].append(it)
    delete_pending(panel_id, pending_done)
    _progress()

    batch_movies, batch_series, batch_registry = [], [], []

    def _flush():
        if batch_movies:
            props_map = {}
            movie_ids = [r["id"] for r in batch_movies
                         if r.get("kind") == "movie"]
            if movie_ids and hasattr(target, "movie_properties_for"):
                try:
                    props_map = target.movie_properties_for(movie_ids)
                except Exception:
                    props_map = {}
            for r in batch_movies:
                if r.get("kind") == "movie":
                    props = _movie_props_with_cover(
                        props_map.get(r["id"]), r["icon"])
                    if props:
                        r["movie_properties"] = props
                r.pop("kind", None)
            target.update_stream_covers(batch_movies)
            batch_movies.clear()
        if batch_series:
            target.update_series_covers(batch_series)
            batch_series.clear()
        if batch_registry:
            register_originals(panel_id, batch_registry)
            batch_registry.clear()

    def _apply_group(group_key, result):
        kind, original = group_key
        items = groups[group_key]
        if isinstance(result, Exception):
            for it in items:
                summary["failed"] += 1
                summary["processed"] += 1
                _example(it["name"] or str(it["id"]), str(result))
                # Fica na fila para tentar de novo depois (pending);
                # no redo, o próximo refazer tenta de novo.
            return
        url, _key, from_cache = result
        for it in items:
            if it["kind"] == "movie":
                batch_movies.append({"id": it["id"], "icon": url,
                                     "kind": "movie"})
            elif it.get("episode_ids"):
                for ep_id in it["episode_ids"]:
                    batch_movies.append({"id": ep_id, "icon": url,
                                         "kind": "series"})
            else:
                batch_series.append({"id": it["id"], "cover": url})
            batch_registry.append({
                "kind": it["kind"], "item_id": it["id"],
                "name": it["name"], "original_url": original,
                "generated_url": url,
                "config_sig": sigs[it["kind"]],
                "episode_ids": it.get("episode_ids") or []})
            summary["generated"] += 1
            if from_cache:
                summary["from_cache"] += 1
            summary["processed"] += 1
            if it.get("pending_id"):
                pending_done.append(it["pending_id"])
        if len(batch_movies) + len(batch_series) >= 100:
            _flush()
            delete_pending(panel_id, pending_done)
            pending_done.clear()
            _progress()
            time.sleep(0.02)  # respiro para não pesar na máquina

    aborted = False
    # 4 gerações ao mesmo tempo: baixa/compõe em paralelo sem
    # saturar a nossa máquina nem o servidor de capas.
    with ThreadPoolExecutor(max_workers=4) as pool:
        futures = {}
        for group_key in order:
            if _aborted():
                aborted = True
                break
            kind, original = group_key
            fut = pool.submit(ensure_generated, storages[kind],
                              data_dir, panel_id, cfgs[kind],
                              original, logo_imgs.get(kind), fetcher)
            futures[fut] = group_key
        for fut in as_completed(futures):
            group_key = futures[fut]
            if _aborted() and not aborted:
                aborted = True
                for other in futures:
                    other.cancel()
            if fut.cancelled():
                summary["processed"] += len(groups[group_key])
                continue
            try:
                result = fut.result()
            except Exception as exc:  # noqa: BLE001
                result = exc
            _apply_group(group_key, result)
            if summary["processed"] % 50 < len(groups[group_key]):
                _progress()
    _flush()
    delete_pending(panel_id, pending_done)
    for store in {id(v): v for v in storages.values()}.values():
        try:
            store.close()
        except Exception:
            pass
    summary["status"] = "aborted" if aborted else "done"
    _progress("abortado" if aborted else "concluido")
    return summary
