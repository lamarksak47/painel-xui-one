"""Normalização de nomes para comparação (ignora maiúsculas, acentos e
sufixos como HD/SD/4K) — regra definida pelo Alan para não duplicar
categorias nem casar canais errados."""
import re
import unicodedata

SUFFIX_TOKENS = {"hd", "sd", "4k", "uhd", "fhd", "fullhd", "hevc", "h265"}


def strip_accents(text: str) -> str:
    if not text:
        return ""
    nfkd = unicodedata.normalize("NFKD", text)
    return "".join(c for c in nfkd if not unicodedata.combining(c))


def normalize(text: str) -> str:
    """Nome normalizado para comparação de igualdade."""
    t = strip_accents(text or "").lower()
    t = re.sub(r"[^a-z0-9 ]+", " ", t)
    return re.sub(r"\s+", " ", t).strip()


def normalize_channel(text: str) -> str:
    """Nome de canal normalizado para casamento entre fontes:
    ignora maiúsculas, acentos e tokens HD/SD/4K."""
    tokens = [t for t in normalize(text).split() if t not in SUFFIX_TOKENS]
    return " ".join(tokens)


def normalize_category(text: str) -> str:
    return normalize(text)


# Tokens de qualidade/formato e marcadores de variante, ignorados ao casar
# um canal com o guia EPG: a programação é a mesma, só muda a qualidade
# (4K, 1080p...), o codec (H.265...) ou o áudio (LEG/LEGENDADO — os
# próprios guias usam "LEG" como variante do mesmo canal).
EPG_QUALITY_TOKENS = {
    "4k", "8k", "uhd", "fhd", "fullhd", "hd", "sd",
    "720p", "1080p", "2160p", "4320p", "hdtv",
    "hdr", "hdr10", "dolby", "dovi", "hevc", "h265", "h264",
    "x264", "x265",
}
EPG_VARIANT_TOKENS = {"leg", "legendado", "legenda"}
EPG_STOPWORDS = {"rede", "tv"}
_EPG_RESOLUTIONS = {"480", "720", "1080", "2160", "4320"}
_EPG_SUFFIXES = sorted(EPG_QUALITY_TOKENS, key=len, reverse=True)


def _strip_epg_suffix(tok: str) -> str:
    """Sufixo de qualidade grudado no nome: "action4k" -> "action".
    Só corta quando sobram 2+ letras (não toca em "x265" etc.)."""
    for suf in _EPG_SUFFIXES:
        if tok.endswith(suf) and len(tok) > len(suf):
            base = tok[: -len(suf)]
            if len(base) >= 2 and not base.isdigit():
                return base
    return tok


def normalize_epg_name(text: str) -> str:
    """Chave de casamento canal -> guia EPG: nome normalizado sem
    maiúsculas/acentos, sem tokens de qualidade/formato (4K, 1080p...,
    com ou sem espaço, grudados no nome ou entre parênteses/colchetes)
    e sem marcadores de variante (LEG/LEGENDADO). O que sobra tem que
    ser IGUAL ao nome do guia normalizado — nunca aproximado: "Band
    Bahia" continua sem casar com "Band SP". Aplica-se a mesma limpeza
    nos dois lados (nome do canal e nome do guia)."""
    t = normalize_channel(text or "")

    def _paren(m):
        inner = m.group(1)
        toks = [x for x in re.split(r"[^a-z0-9]+", inner.lower()) if x]
        if toks and all(x in EPG_QUALITY_TOKENS for x in toks):
            return " "
        return m.group(0)

    t = re.sub(r"\(([^)]*)\)", _paren, t)
    t = re.sub(r"\[([^\]]*)\]", _paren, t)
    toks = t.split()
    out = []
    i = 0
    while i < len(toks):
        tok = toks[i]
        # "720 p" / "4 k": número de resolução + letra solta
        if i + 1 < len(toks):
            nxt = toks[i + 1]
            if tok in _EPG_RESOLUTIONS and nxt in {"p", "i"}:
                i += 2
                continue
            if tok in {"2", "4", "8"} and nxt == "k":
                i += 2
                continue
            if tok == "h" and nxt in {"264", "265"}:
                i += 2
                continue
        if tok in {"264", "265"}:
            i += 1
            continue
        base = _strip_epg_suffix(tok)
        if (base in EPG_QUALITY_TOKENS or base in EPG_VARIANT_TOKENS
                or base in EPG_STOPWORDS):
            i += 1
            continue
        out.append(base)
        i += 1
    return " ".join(out)


SERIES_EP_RE = re.compile(r"\s*[Ss](\d{1,2})[Ee](\d{1,3})\b")


def series_name_from_title(title: str) -> str:
    """'Minha Série S01E02 - Episódio' -> 'Minha Série'."""
    t = SERIES_EP_RE.split(title or "", maxsplit=1)
    base = t[0] if t else title
    base = re.sub(r"[-–—:]\s*$", "", base).strip()
    return base
