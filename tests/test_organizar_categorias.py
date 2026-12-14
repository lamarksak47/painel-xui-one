"""Organizar categorias no XuiTarget: regressão do Internal Server Error.

O fim da classe XuiTarget tinha virado cópia do LocalTarget
(staging_categories/self.db), então listar categorias no XUI real
quebrava com AttributeError. Estes testes usam uma conexão MySQL
falsa e garantem que os métodos falam com streams_categories.
"""
from app.panel.target import XuiTarget


class FakeCursor:
    def __init__(self, conn):
        self.conn = conn
        self.rowcount = 0
        self._rows = []

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False

    def execute(self, sql, args=None):
        self.conn.queries.append((sql, args))
        if "FROM streams_categories" in sql and "category_name" in sql:
            self._rows = [
                {"id": 10, "category_name": "CANAIS | ABERTOS",
                 "cat_order": 1, "is_adult": 0},
                {"id": 11, "category_name": "CANAIS | ESPORTE",
                 "cat_order": 2, "is_adult": 0},
            ]
        elif "FROM streams_categories" in sql:
            self._rows = [{"id": 10}, {"id": 11}]
        elif "FROM streams" in sql:
            # Formato atual da contagem: agrupa pelo texto de
            # category_id e soma cada id do array — item em duas
            # categorias ('[10, 11]', ex.: original + Top 10)
            # conta nas duas. O fake antigo devolvia {'cid', 'n'}
            # (só a primeira categoria) e ficou desatualizado
            # quando a contagem passou a enxergar o array inteiro;
            # a contagem nova é a certa, senão a categoria Top 10
            # apareceria com 0 itens no Organizar categorias.
            self._rows = [{"category_id": "[10]", "n": 40},
                          {"category_id": "[10, 11]", "n": 10},
                          {"category_id": "[11]", "n": 7}]
        else:
            self._rows = []
        self.rowcount = len(self._rows)

    def executemany(self, sql, pairs):
        self.conn.queries.append((sql, list(pairs)))
        self.rowcount = len(pairs)

    def fetchall(self):
        return self._rows


class FakeConn:
    def __init__(self):
        self.queries = []
        self.committed = False
        self.closed = False

    def cursor(self):
        return FakeCursor(self)

    def get_autocommit(self):
        return False

    def commit(self):
        self.committed = True

    def close(self):
        self.closed = True


def _target(conn):
    t = XuiTarget({"host": "x", "database": "xui"}, "segredo")
    t._conn = lambda: conn
    return t


def test_categories_with_counts_fala_com_xui():
    conn = FakeConn()
    cats = _target(conn).categories_with_counts("channel")
    assert [c["name"] for c in cats] == ["CANAIS | ABERTOS", "CANAIS | ESPORTE"]
    # 40 só na 10 + 10 nas duas + 7 só na 11: quem está em duas
    # categorias conta nas duas.
    assert [c["items"] for c in cats] == [50, 17]
    assert all("staging" not in sql for sql, _ in conn.queries)


def test_set_category_order_grava_cat_order():
    conn = FakeConn()
    out = _target(conn).set_category_order("channel", [11, 10, 999])
    assert out == {"updated": 2}
    updates = [a for sql, a in conn.queries if sql.startswith("UPDATE")]
    assert updates == [[(1, 11), (2, 10)]]
    assert conn.committed


def test_wipe_e_get_nao_usam_staging():
    import inspect
    for name in ("wipe_kind", "categories_with_counts",
                 "set_category_order", "get"):
        src = inspect.getsource(getattr(XuiTarget, name))
        assert "staging" not in src and "self.db" not in src, name
