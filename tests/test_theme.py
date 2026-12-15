"""Tema claro/escuro: botão na lateral, escolha guardada e sem piscar."""
import os

STATIC = os.path.join(os.path.dirname(__file__), "..", "app", "static")


def _read(*parts):
    with open(os.path.join(STATIC, *parts), encoding="utf-8") as f:
        return f.read()


def _luminance(hex_color):
    values = [int(hex_color[i:i + 2], 16) / 255 for i in (1, 3, 5)]
    values = [v / 12.92 if v <= 0.03928 else ((v + 0.055) / 1.055) ** 2.4
              for v in values]
    return 0.2126 * values[0] + 0.7152 * values[1] + 0.0722 * values[2]


def _contrast(a, b):
    la, lb = sorted((_luminance(a), _luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


def test_botao_na_lateral_painel_admin_e_login():
    panel = _read("panel", "index.html")
    admin = _read("admin", "index.html")
    # login, barra do celular e barra lateral do painel
    assert panel.count("data-theme-toggle") == 3
    assert 'id="sidebar"' in panel
    sidebar = panel.split('id="sidebar"', 1)[1]
    assert "data-theme-toggle" in sidebar.split("conn-seal", 1)[0]
    assert 'aria-label="Ativar tema claro"' in panel
    # logins e barra lateral do admin
    assert admin.count("data-theme-toggle") == 4
    assert 'class="side"' in admin
    assert "data-theme-toggle" in admin.split('class="side"', 1)[1].split(
        "admin-name", 1)[0]


def test_tema_aplicado_antes_do_css_e_guardado():
    panel = _read("panel", "index.html")
    admin = _read("admin", "index.html")
    assert panel.index("theme.js") < panel.index("panel/style.css")
    assert admin.index("theme.js") < admin.index("shared.css")
    js = _read("theme.js")
    assert 'localStorage.getItem(KEY)' in js
    assert 'localStorage.setItem(KEY, theme)' in js
    assert '"alpsync-theme"' in js
    assert 'return value === "light" || value === "dark" ? value : "dark"' in js
    assert 'data-theme' in js and 'theme-color' in js
    # lua no escuro, sol no claro, com rótulo da ação contrária
    assert "light ? SUN : MOON" in js
    assert "Ativar tema escuro" in js and "Ativar tema claro" in js
    assert "aria-pressed" in js


def test_tema_claro_cobre_telas_e_estados():
    panel_css = _read("panel", "style.css")
    shared_css = _read("shared.css")
    for css in (panel_css, shared_css):
        assert ':root[data-theme="light"]' in css
        assert "color-scheme:light" in css
        assert css.count("{") == css.count("}")
    for selector in (
        "#login-view", "aside", ".card", ".panel", "input[type=text]",
        ".btn.primary", ".btn.danger", ".msg.ok", ".msg.err", ".msg.warn",
        "table", ".progress-fill", ".meter-fill", ".log-box",
        "#bottom-nav", "#app-topbar", ".push-box", ".heavy-modal",
    ):
        assert f':root[data-theme="light"] {selector}' in panel_css or \
            f':root[data-theme="light"]{selector}' in panel_css or \
            selector in panel_css.split(':root[data-theme="light"]', 1)[1]
    for selector in ("aside.side", ".card", "input", ".btn.secondary",
                     ".badge.active", ".badge.expired", ".stat"):
        assert selector in shared_css.split(':root[data-theme="light"]', 1)[1]


def test_contraste_tema_claro_legivel():
    # texto, secundário, marca e estados sobre fundo/cartão claros
    assert _contrast("#142638", "#ffffff") >= 7
    assert _contrast("#4d6478", "#ffffff") >= 4.5
    assert _contrast("#ffffff", "#0f766e") >= 4.5
    assert _contrast("#065f46", "#dcfce7") >= 4.5
    assert _contrast("#991b1b", "#fee2e2") >= 4.5
    assert _contrast("#92400e", "#fef3c7") >= 4.5
    assert _contrast("#1d4ed8", "#dbeafe") >= 4.5


def test_novidade_do_tema_semeada():
    with open(os.path.join(os.path.dirname(__file__), "..", "app",
                           "models.py"), encoding="utf-8") as f:
        models = f.read()
    assert "tema-claro-escuro-20261215" in models
    assert "Tema claro e escuro no painel" in models
