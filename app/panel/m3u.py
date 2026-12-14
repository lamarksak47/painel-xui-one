"""Leitura e classificação de listas M3U — entrada SOMENTE por link
(nunca upload de arquivo), conforme definido pelo Alan."""
import re
from dataclasses import dataclass, field

from .normalize import SERIES_EP_RE, series_name_from_title

EXTINF_RE = re.compile(r'#EXTINF:-?\d+\s*(.*)', re.IGNORECASE)
ATTR_RE = re.compile(r'([a-zA-Z0-9_-]+)="([^"]*)"')


@dataclass
class M3UItem:
    name: str
    url: str
    group: str = ""
    tvg_id: str = ""
    tvg_name: str = ""
    tvg_logo: str = ""
    kind: str = "channel"  # channel | movie | series
    series: str = ""
    season: int = 0
    episode: int = 0
    # Metadados (API do provedor / TMDB) — preenchidos quando disponíveis.
    # O snapshot guardado no painel precisa incluir esses campos (ver
    # main.py), senão eles se perdem entre Ler link e sincronizar.
    tmdb_id: str = ""
    year: int = 0
    rating: float = 0.0
    plot: str = ""
    cast: str = ""
    director: str = ""
    genre: str = ""
    release_date: str = ""
    trailer: str = ""
    runtime: int = 0
    cover: str = ""
    movie_properties: str = ""
    # Id da categoria de destino já resolvido pela sincronia
    # (categorização automática): a inserção usa ele direto, sem
    # procurar a categoria pelo nome de novo. None = fluxo manual.
    category_id: object = None


@dataclass
class M3UList:
    items: list = field(default_factory=list)

    @property
    def movies(self):
        return [i for i in self.items if i.kind == "movie"]

    @property
    def series_episodes(self):
        return [i for i in self.items if i.kind == "series"]

    @property
    def channels(self):
        return [i for i in self.items if i.kind == "channel"]

    @property
    def series_names(self):
        seen, out = set(), []
        for i in self.series_episodes:
            if i.series and i.series not in seen:
                seen.add(i.series)
                out.append(i.series)
        return out

    @property
    def categories(self):
        seen, out = set(), []
        for i in self.items:
            if i.group and i.group not in seen:
                seen.add(i.group)
                out.append(i.group)
        return out

    def counts(self):
        return {
            "total": len(self.items),
            "movies": len(self.movies),
            "series": len(self.series_names),
            "episodes": len(self.series_episodes),
            "channels": len(self.channels),
        }


# Grupos de séries conhecidos (nomes de plataformas/produtoras) — numa lista
# M3U de VOD, esses grupos são séries, e os grupos de gênero (Ação, Drama…)
# são filmes. Usado só como desempate quando a URL não diz nada.
SERIES_GROUPS = {
    "netflix", "disney plus", "disney+", "max", "globoplay", "amazon prime video",
    "apple tv plus", "paramount", "discovery plus", "crunchyroll", "star plus",
    "hbo max", "funimation now", "sbt", "direc tv", "directv", "dorama", "novelas",
    "turcas", "mexicanas", "indianas", "portuguesas", "brasil paralelo",
    "claro video", "plutotv", "lionsgate", "amc plus", "outras produtoras", "docu",
}

MOVIE_GROUP_WORDS = ("filme", "filmes", "movie", "movies", "cinema", "lançamento", "lancamento")


def classify(name: str, group: str, url: str = "") -> tuple[str, str, int, int]:
    """Classifica um item da lista. A URL é o sinal mais confiável nas
    listas Xtream/XUI: /movie/ é filme, /series/ é série, /live/ é canal.
    Sem URL, usa nome (SxxExx), grupo e extensão do arquivo."""
    g = (group or "").lower()
    n = name or ""
    u = (url or "").lower()
    # 1) URL: /movie/, /series/ ou /live/ no caminho.
    m = re.search(r"/(movie|filme|series|serie|live|tv|vod)/", u)
    if m:
        seg = m.group(1)
        if seg in ("movie", "filme"):
            return "movie", "", 0, 0
        if seg in ("series", "serie"):
            ep = SERIES_EP_RE.search(n)
            if ep:
                return "series", series_name_from_title(n), int(ep.group(1)), int(ep.group(2))
            return "series", series_name_from_title(n), 0, 0
        return "channel", "", 0, 0
    # 2) Nome com SxxExx é episódio de série.
    ep = SERIES_EP_RE.search(n)
    if ep:
        return "series", series_name_from_title(n), int(ep.group(1)), int(ep.group(2))
    # 3) Grupo de filme ou de série conhecida.
    if any(w in g for w in MOVIE_GROUP_WORDS):
        return "movie", "", 0, 0
    if any(w in g for w in ("série", "serie", "series", "temporada")):
        return "series", series_name_from_title(n), 0, 0
    if g.strip() in SERIES_GROUPS:
        return "series", series_name_from_title(n), 0, 0
    # 4) Extensão: arquivo de vídeo (.mp4/.mkv) é VOD = filme; .m3u8/.ts é canal.
    if re.search(r"\.(mp4|mkv|avi|mov|webm)(\?|$)", u):
        return "movie", "", 0, 0
    if re.search(r"\.(m3u8|ts)(\?|$)", u):
        return "channel", "", 0, 0
    return "channel", "", 0, 0


def parse_m3u(text: str) -> M3UList:
    items: list[M3UItem] = []
    lines = [ln.strip() for ln in text.splitlines() if ln.strip()]
    i = 0
    while i < len(lines):
        line = lines[i]
        m = EXTINF_RE.match(line)
        if m:
            attrs = dict(ATTR_RE.findall(m.group(1)))
            # nome fica depois da última vírgula
            name = m.group(1).split(",")[-1].strip() if "," in m.group(1) else ""
            name = attrs.get("tvg-name") or name
            url = ""
            if i + 1 < len(lines) and not lines[i + 1].startswith("#"):
                url = lines[i + 1]
                i += 1
            group = attrs.get("group-title", "")
            kind, series, season, episode = classify(name, group, url)
            items.append(M3UItem(
                name=name, url=url, group=group,
                tvg_id=attrs.get("tvg-id", ""),
                tvg_name=attrs.get("tvg-name", ""),
                tvg_logo=attrs.get("tvg-logo", ""),
                kind=kind, series=series, season=season, episode=episode,
            ))
        i += 1
    return M3UList(items)


def fetch_m3u(url: str, timeout: int = 60) -> M3UList:
    import requests
    resp = requests.get(url, timeout=timeout, headers={
        "User-Agent": "Painel-XUI-One/1.0 (sincronizador M3U)"})
    resp.raise_for_status()
    return parse_m3u(resp.text)
