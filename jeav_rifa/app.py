"""
Rifa de Casamento por Nome — Jennifer & Patrick
Estrutura enxuta: 1 backend Flask (API JSON + SQLite) e 1 frontend (templates/index.html).
Sem login, venda por nome (padrão R$ 10,00 editável, múltiplas entradas por pessoa),
rankings, sorteador por nome e backup.
"""
import csv
import io
import json
import os
import re
import secrets
import sqlite3
import unicodedata
from datetime import datetime

from flask import (Flask, Response, g, jsonify, render_template,
                   request, session)

BASE = os.path.dirname(os.path.abspath(__file__))
DB_PATH = os.environ.get("RIFA_DB", os.path.join(BASE, "rifa_casamento.db"))

TITULO_PADRAO = "Rifa de Casamento — Jennifer & Patrick"
PREMIO_PADRAO = "Pix de R$ 600,00"
VALOR_UNIDADE_PADRAO_CENTAVOS = 1000   # R$ 10,00 por nome
META_PADRAO_CENTAVOS = 60000           # R$ 600,00
MAX_ENTRADAS_POR_VENDA = 200
VENDEDORES_INICIAIS = ["Jennifer", "Patrick"]

app = Flask(__name__)


def _chave_secreta():
    env = os.environ.get("RIFA_SECRET")
    if env:
        return env
    caminho = os.path.join(BASE, ".secret_key")
    if not os.path.exists(caminho):
        with open(caminho, "w", encoding="utf-8") as f:
            f.write(secrets.token_hex(32))
    with open(caminho, encoding="utf-8") as f:
        return f.read().strip()


app.secret_key = _chave_secreta()
app.config.update(
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    MAX_CONTENT_LENGTH=5 * 1024 * 1024,
)

# ---------------------------------------------------------------- utilidades


def norm(texto):
    t = unicodedata.normalize("NFKD", str(texto or ""))
    t = "".join(c for c in t if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", t).strip().lower()


def brl(centavos):
    reais = (centavos or 0) / 100
    s = f"{reais:,.2f}"
    return "R$ " + s.replace(",", "X").replace(".", ",").replace("X", ".")


def moeda_input(centavos):
    reais = (centavos or 0) / 100
    return f"{reais:.2f}".replace(".", ",")


def agora():
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def parse_centavos(txt):
    t = (str(txt) if txt is not None else "").strip()
    t = t.replace("R$", "").replace(" ", "")
    if not t:
        return None
    if "," in t:
        t = t.replace(".", "").replace(",", ".")
    elif re.fullmatch(r"\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        v = float(t)
    except ValueError:
        return None
    if v < 0:
        return None
    return int(round(v * 100))


app.jinja_env.filters["brl"] = brl

# ---------------------------------------------------------------- banco

SCHEMA = """
CREATE TABLE IF NOT EXISTS vendedores (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    nome TEXT NOT NULL,
    nome_norm TEXT NOT NULL UNIQUE,
    criado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS vendas (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    compra_id INTEGER NOT NULL,
    vendedor_id INTEGER REFERENCES vendedores(id),
    comprador TEXT NOT NULL,
    contato TEXT NOT NULL DEFAULT '',
    valor_centavos INTEGER NOT NULL DEFAULT 1000,
    pago INTEGER NOT NULL DEFAULT 1,
    observacao TEXT NOT NULL DEFAULT '',
    criado_em TEXT NOT NULL
);

CREATE INDEX IF NOT EXISTS idx_vendas_vendedor ON vendas(vendedor_id, pago);
CREATE INDEX IF NOT EXISTS idx_vendas_compra ON vendas(compra_id);
CREATE INDEX IF NOT EXISTS idx_vendas_pago ON vendas(pago);

CREATE TABLE IF NOT EXISTS sorteios (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    venda_id INTEGER,
    comprador TEXT NOT NULL,
    vendedor TEXT NOT NULL,
    contato TEXT NOT NULL DEFAULT '',
    premio TEXT NOT NULL DEFAULT '',
    sorteado_em TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS config (
    chave TEXT PRIMARY KEY,
    valor TEXT NOT NULL
);
"""


def get_db():
    if "db" not in g:
        g.db = sqlite3.connect(DB_PATH, timeout=15)
        g.db.row_factory = sqlite3.Row
        g.db.execute("PRAGMA foreign_keys = ON")
        g.db.execute("PRAGMA busy_timeout = 10000")
    return g.db


@app.teardown_appcontext
def fechar_db(_exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def get_config(db, chave, padrao=""):
    r = db.execute("SELECT valor FROM config WHERE chave=?", (chave,)).fetchone()
    return r["valor"] if r else padrao


def set_config(db, chave, valor):
    db.execute(
        "INSERT INTO config (chave, valor) VALUES (?, ?) "
        "ON CONFLICT(chave) DO UPDATE SET valor=excluded.valor",
        (chave, str(valor)),
    )


def get_configs(db):
    return {
        "titulo": get_config(db, "titulo", TITULO_PADRAO),
        "premio_descricao": get_config(db, "premio_descricao", PREMIO_PADRAO),
        "valor_unidade_centavos": int(get_config(db, "valor_unidade_centavos", VALOR_UNIDADE_PADRAO_CENTAVOS)),
        "meta_centavos": int(get_config(db, "meta_centavos", META_PADRAO_CENTAVOS)),
    }


def init_db():
    db = sqlite3.connect(DB_PATH, timeout=15)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA foreign_keys = ON")
    db.executescript(SCHEMA)

    defaults = {
        "titulo": TITULO_PADRAO,
        "premio_descricao": PREMIO_PADRAO,
        "valor_unidade_centavos": str(VALOR_UNIDADE_PADRAO_CENTAVOS),
        "meta_centavos": str(META_PADRAO_CENTAVOS),
    }
    for k, v in defaults.items():
        if not db.execute("SELECT 1 FROM config WHERE chave=?", (k,)).fetchone():
            db.execute("INSERT INTO config (chave, valor) VALUES (?, ?)", (k, v))

    if db.execute("SELECT COUNT(*) FROM vendedores").fetchone()[0] == 0:
        for nome in VENDEDORES_INICIAIS:
            db.execute(
                "INSERT INTO vendedores (nome, nome_norm, criado_em) VALUES (?, ?, ?)",
                (nome, norm(nome), agora()),
            )
    db.commit()
    db.close()


def montar_estado(db):
    cfg = get_configs(db)
    vendedores = [
        {
            "id": r["id"],
            "nome": r["nome"],
            "nome_norm": r["nome_norm"],
            "criado_em": r["criado_em"],
        }
        for r in db.execute(
            "SELECT id, nome, nome_norm, criado_em FROM vendedores ORDER BY nome_norm ASC"
        ).fetchall()
    ]
    vendas = [
        {
            "id": r["id"],
            "compra_id": r["compra_id"],
            "vendedor_id": r["vendedor_id"],
            "comprador": r["comprador"],
            "contato": r["contato"],
            "valor_centavos": r["valor_centavos"],
            "pago": bool(r["pago"]),
            "observacao": r["observacao"],
            "criado_em": r["criado_em"],
        }
        for r in db.execute(
            """SELECT id, compra_id, vendedor_id, comprador, contato,
                      valor_centavos, pago, observacao, criado_em
               FROM vendas
               ORDER BY id ASC"""
        ).fetchall()
    ]
    sorteios = [
        {
            "id": r["id"],
            "venda_id": r["venda_id"],
            "comprador": r["comprador"],
            "vendedor": r["vendedor"],
            "contato": r["contato"],
            "premio": r["premio"],
            "sorteado_em": r["sorteado_em"],
        }
        for r in db.execute(
            """SELECT id, venda_id, comprador, vendedor, contato, premio, sorteado_em
               FROM sorteios
               ORDER BY id ASC"""
        ).fetchall()
    ]
    return {
        "version": 2,
        "config": cfg,
        "vendedores": vendedores,
        "vendas": vendas,
        "sorteios": sorteios,
    }


def nova_compra_id(db):
    return db.execute("SELECT COALESCE(MAX(compra_id), 0) + 1 FROM vendas").fetchone()[0]


def obter_ou_criar_vendedor(db, nome_bruto):
    nome = re.sub(r"\s+", " ", str(nome_bruto or "")).strip()[:60]
    if not nome:
        return None
    chave = norm(nome)
    r = db.execute("SELECT id FROM vendedores WHERE nome_norm=?", (chave,)).fetchone()
    if r:
        return r["id"]
    cur = db.execute(
        "INSERT INTO vendedores (nome, nome_norm, criado_em) VALUES (?, ?, ?)",
        (nome, chave, agora()),
    )
    return cur.lastrowid


def contar_entradas_comprador(db, comprador_norm):
    pagos = 0
    pendentes = 0
    for r in db.execute("SELECT comprador, pago FROM vendas").fetchall():
        if norm(r["comprador"]) == comprador_norm:
            if r["pago"]:
                pagos += 1
            else:
                pendentes += 1
    return pagos, pendentes


def json_payload():
    dados = request.get_json(silent=True)
    return dados if isinstance(dados, dict) else {}

# ---------------------------------------------------------------- CSRF & cache


@app.before_request
def proteger_csrf():
    if request.method in ("POST", "PUT", "PATCH", "DELETE"):
        tok = session.get("csrf")
        enviado = request.headers.get("X-CSRF") or request.form.get("csrf")
        if not enviado and request.is_json:
            enviado = (request.get_json(silent=True) or {}).get("csrf")
        if not tok or not enviado or not secrets.compare_digest(tok, str(enviado)):
            return jsonify(erro="Sessão expirada. Atualize a página e tente novamente."), 400


@app.after_request
def evitar_cache_api(resp):
    if request.path.startswith("/api/"):
        resp.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        resp.headers["Pragma"] = "no-cache"
    return resp


@app.errorhandler(413)
def erro_arquivo_grande(_e):
    return jsonify(erro="Arquivo muito grande (limite de 5 MB)."), 413

# ---------------------------------------------------------------- página principal


@app.route("/")
def index():
    if "csrf" not in session:
        session["csrf"] = secrets.token_hex(16)
    db = get_db()
    estado = montar_estado(db)
    return render_template("index.html", csrf=session["csrf"], estado_inicial=estado)

# ---------------------------------------------------------------- API JSON


@app.route("/api/estado")
def api_estado():
    db = get_db()
    return jsonify(montar_estado(db))


@app.post("/api/vendas")
def api_criar_venda():
    db = get_db()
    cfg = get_configs(db)
    d = json_payload()

    comprador = re.sub(r"\s+", " ", str(d.get("comprador") or "")).strip()[:80]
    contato = str(d.get("contato") or "").strip()[:60]
    vendedor_nome = str(d.get("vendedor") or "").strip()
    observacao = str(d.get("observacao") or "").strip()[:160]
    pago = 1 if d.get("pago", True) else 0

    if d.get("valor_centavos") is not None:
        try:
            valor_cent = int(d.get("valor_centavos"))
        except (TypeError, ValueError):
            valor_cent = None
    elif str(d.get("valor_unitario") or "").strip():
        valor_cent = parse_centavos(d.get("valor_unitario"))
    else:
        valor_cent = cfg["valor_unidade_centavos"]

    try:
        qtd = int(d.get("quantidade", 1))
    except (TypeError, ValueError):
        qtd = 0

    if not comprador:
        return jsonify(erro="Informe o nome de quem comprou."), 400
    if valor_cent is None or valor_cent <= 0:
        return jsonify(erro="Informe um valor válido por nome (maior que R$ 0,00)."), 400
    if qtd <= 0:
        return jsonify(erro="Informe uma quantidade válida (1 ou mais)."), 400
    if qtd > MAX_ENTRADAS_POR_VENDA:
        return jsonify(erro=f"O máximo por venda é {MAX_ENTRADAS_POR_VENDA} nomes."), 400

    vendedor_id = obter_ou_criar_vendedor(db, vendedor_nome)
    cid = nova_compra_id(db)
    data_hora = agora()

    db.executemany(
        """INSERT INTO vendas
           (compra_id, vendedor_id, comprador, contato,
            valor_centavos, pago, observacao, criado_em)
           VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
        [(cid, vendedor_id, comprador, contato, valor_cent, pago, observacao, data_hora)] * qtd,
    )
    db.commit()

    total_pagos, total_pend = contar_entradas_comprador(db, norm(comprador))
    total = qtd * valor_cent
    status_txt = "pago" if pago else "pendente"
    unidade = "nome" if qtd == 1 else "nomes"
    extra = ""
    if pago and total_pagos > qtd:
        extra = f" (total na urna: {total_pagos} pagos)"
    elif not pago and total_pend > qtd:
        extra = f" (total pendente: {total_pend})"

    mensagem = f"Venda registrada ({status_txt}): {comprador} — {qtd} {unidade} • {brl(total)}{extra}."
    return jsonify(ok=True, mensagem=mensagem, compra_id=cid, estado=montar_estado(db)), 201


@app.post("/api/compras/<int:cid>/toggle_pago")
def api_toggle_pago_compra(cid):
    db = get_db()
    r = db.execute("SELECT COUNT(*) AS n, SUM(pago) AS p FROM vendas WHERE compra_id=?", (cid,)).fetchone()
    if not r or r["n"] == 0:
        return jsonify(erro="Compra não encontrada."), 404
    novo = 0 if r["p"] == r["n"] else 1
    db.execute("UPDATE vendas SET pago=? WHERE compra_id=?", (novo, cid))
    db.commit()
    return jsonify(
        ok=True,
        pago=bool(novo),
        mensagem="Compra marcada como paga." if novo else "Compra marcada como pendente.",
        estado=montar_estado(db),
    )


@app.put("/api/compras/<int:cid>")
def api_editar_compra(cid):
    db = get_db()
    rows = db.execute(
        "SELECT id, criado_em FROM vendas WHERE compra_id=? ORDER BY id ASC",
        (cid,),
    ).fetchall()
    if not rows:
        return jsonify(erro="Compra não encontrada."), 404

    d = json_payload()
    comprador = re.sub(r"\s+", " ", str(d.get("comprador") or "")).strip()[:80]
    contato = str(d.get("contato") or "").strip()[:60]
    vendedor_nome = str(d.get("vendedor") or "").strip()
    observacao = str(d.get("observacao") or "").strip()[:160]
    pago = 1 if d.get("pago", True) else 0

    if d.get("valor_centavos") is not None:
        try:
            valor_cent = int(d.get("valor_centavos"))
        except (TypeError, ValueError):
            valor_cent = None
    else:
        valor_cent = parse_centavos(d.get("valor_unitario"))

    qtd_atual = len(rows)
    try:
        qtd_nova = int(d.get("quantidade", qtd_atual))
    except (TypeError, ValueError):
        return jsonify(erro="Informe uma quantidade válida (1 ou mais)."), 400

    if not comprador:
        return jsonify(erro="Informe o nome de quem comprou."), 400
    if valor_cent is None or valor_cent <= 0:
        return jsonify(erro="Informe um valor válido por nome."), 400
    if qtd_nova <= 0:
        return jsonify(erro="A quantidade precisa ser de pelo menos 1 nome."), 400
    if qtd_nova > MAX_ENTRADAS_POR_VENDA:
        return jsonify(erro=f"O máximo por compra é {MAX_ENTRADAS_POR_VENDA} nomes."), 400

    removiveis_ids = []
    if qtd_nova < qtd_atual:
        ids = [r["id"] for r in rows]
        ph = ",".join("?" for _ in ids)
        sorteados = {
            r[0]
            for r in db.execute(
                f"SELECT venda_id FROM sorteios WHERE venda_id IN ({ph})",
                ids,
            ).fetchall()
        }
        removiveis = [vid for vid in reversed(ids) if vid not in sorteados]
        precisa_remover = qtd_atual - qtd_nova
        if len(removiveis) < precisa_remover:
            n_sort = len(sorteados)
            return jsonify(
                erro=(
                    f"Não é possível reduzir para {qtd_nova}: {n_sort} "
                    f"{'entrada desta compra já foi sorteada' if n_sort == 1 else 'entradas desta compra já foram sorteadas'}."
                )
            ), 409
        removiveis_ids = removiveis[:precisa_remover]

    vendedor_id = obter_ou_criar_vendedor(db, vendedor_nome)
    db.execute(
        """UPDATE vendas
           SET comprador=?, contato=?, vendedor_id=?, observacao=?, pago=?, valor_centavos=?
           WHERE compra_id=?""",
        (comprador, contato, vendedor_id, observacao, pago, valor_cent, cid),
    )

    if qtd_nova > qtd_atual:
        faltam = qtd_nova - qtd_atual
        db.executemany(
            """INSERT INTO vendas
               (compra_id, vendedor_id, comprador, contato,
                valor_centavos, pago, observacao, criado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?)""",
            [(cid, vendedor_id, comprador, contato, valor_cent, pago, observacao, rows[0]["criado_em"])] * faltam,
        )
    elif removiveis_ids:
        ph_del = ",".join("?" for _ in removiveis_ids)
        db.execute(f"DELETE FROM vendas WHERE id IN ({ph_del})", removiveis_ids)

    db.commit()
    return jsonify(ok=True, mensagem="Compra atualizada.", estado=montar_estado(db))


@app.delete("/api/compras/<int:cid>")
def api_excluir_compra(cid):
    db = get_db()
    n = db.execute("DELETE FROM vendas WHERE compra_id=?", (cid,)).rowcount
    if n == 0:
        return jsonify(erro="Compra não encontrada."), 404
    db.commit()
    msg = f"{n} {'nome removido.' if n == 1 else 'nomes removidos.'}"
    return jsonify(ok=True, mensagem=msg, estado=montar_estado(db))


@app.delete("/api/vendas/<int:vid>")
def api_excluir_entrada(vid):
    db = get_db()
    r = db.execute("SELECT comprador FROM vendas WHERE id=?", (vid,)).fetchone()
    if not r:
        return jsonify(erro="Registro não encontrado."), 404
    db.execute("DELETE FROM vendas WHERE id=?", (vid,))
    db.commit()
    return jsonify(ok=True, mensagem=f"Uma entrada de {r['comprador']} foi removida.", estado=montar_estado(db))


@app.post("/api/sorteio/sortear")
def api_sortear():
    db = get_db()
    cfg = get_configs(db)
    d = json_payload()
    premio = re.sub(r"\s+", " ", str(d.get("premio") or "")).strip()[:80] or cfg["premio_descricao"]

    cand = db.execute(
        """SELECT v.id, v.comprador, v.contato,
                  COALESCE(vd.nome, 'Sem vendedor') AS vendedor
           FROM vendas v
           LEFT JOIN vendedores vd ON vd.id = v.vendedor_id
           WHERE v.pago = 1
             AND v.id NOT IN (SELECT venda_id FROM sorteios WHERE venda_id IS NOT NULL)"""
    ).fetchall()
    if not cand:
        return jsonify(erro="Não há nomes pagos disponíveis para sortear."), 400

    w = secrets.choice(cand)
    data_hora = agora()
    cur = db.execute(
        """INSERT INTO sorteios (venda_id, comprador, vendedor, contato, premio, sorteado_em)
           VALUES (?, ?, ?, ?, ?, ?)""",
        (w["id"], w["comprador"], w["vendedor"], w["contato"], premio, data_hora),
    )
    db.commit()
    sorteio = {
        "id": cur.lastrowid,
        "venda_id": w["id"],
        "comprador": w["comprador"],
        "vendedor": w["vendedor"],
        "contato": w["contato"],
        "premio": premio,
        "sorteado_em": data_hora,
    }
    return jsonify(ok=True, sorteio=sorteio, restantes=len(cand) - 1, estado=montar_estado(db))


@app.delete("/api/sorteios/<int:sid>")
def api_excluir_sorteio(sid):
    db = get_db()
    n = db.execute("DELETE FROM sorteios WHERE id=?", (sid,)).rowcount
    if n == 0:
        return jsonify(erro="Sorteio não encontrado."), 404
    db.commit()
    return jsonify(
        ok=True,
        mensagem="Sorteio removido. Essa entrada voltou para a urna.",
        estado=montar_estado(db),
    )


@app.put("/api/config")
def api_salvar_config():
    db = get_db()
    d = json_payload()
    titulo = re.sub(r"\s+", " ", str(d.get("titulo") or "")).strip()[:80]
    premio = re.sub(r"\s+", " ", str(d.get("premio_descricao") or "")).strip()[:80] or PREMIO_PADRAO

    try:
        unit = int(d.get("valor_unidade_centavos"))
    except (TypeError, ValueError):
        unit = 0
    try:
        meta = int(d.get("meta_centavos"))
    except (TypeError, ValueError):
        meta = 0

    if not titulo:
        return jsonify(erro="Informe um título para a rifa."), 400
    if unit <= 0:
        return jsonify(erro="Informe um valor padrão válido por nome."), 400
    if meta <= 0:
        return jsonify(erro="Informe uma meta/prêmio válido."), 400

    set_config(db, "titulo", titulo)
    set_config(db, "premio_descricao", premio)
    set_config(db, "valor_unidade_centavos", unit)
    set_config(db, "meta_centavos", meta)
    db.commit()
    return jsonify(ok=True, mensagem="Configurações salvas.", estado=montar_estado(db))


@app.post("/api/vendedores")
def api_criar_vendedor():
    db = get_db()
    d = json_payload()
    nome = re.sub(r"\s+", " ", str(d.get("nome") or "")).strip()[:60]
    if len(nome) < 2:
        return jsonify(erro="Informe o nome do vendedor."), 400
    if db.execute("SELECT 1 FROM vendedores WHERE nome_norm=?", (norm(nome),)).fetchone():
        return jsonify(erro="Já existe um vendedor com esse nome."), 409
    db.execute(
        "INSERT INTO vendedores (nome, nome_norm, criado_em) VALUES (?, ?, ?)",
        (nome, norm(nome), agora()),
    )
    db.commit()
    return jsonify(ok=True, mensagem=f"Vendedor {nome} adicionado.", estado=montar_estado(db)), 201


@app.put("/api/vendedores/<int:vid>")
def api_renomear_vendedor(vid):
    db = get_db()
    if not db.execute("SELECT 1 FROM vendedores WHERE id=?", (vid,)).fetchone():
        return jsonify(erro="Vendedor não encontrado."), 404
    d = json_payload()
    novo = re.sub(r"\s+", " ", str(d.get("nome") or "")).strip()[:60]
    if len(novo) < 2:
        return jsonify(erro="Nome inválido."), 400
    if db.execute("SELECT 1 FROM vendedores WHERE nome_norm=? AND id<>?", (norm(novo), vid)).fetchone():
        return jsonify(erro="Já existe outro vendedor com esse nome."), 409
    db.execute("UPDATE vendedores SET nome=?, nome_norm=? WHERE id=?", (novo, norm(novo), vid))
    db.commit()
    return jsonify(ok=True, mensagem="Nome atualizado.", estado=montar_estado(db))


@app.delete("/api/vendedores/<int:vid>")
def api_excluir_vendedor(vid):
    db = get_db()
    if not db.execute("SELECT 1 FROM vendedores WHERE id=?", (vid,)).fetchone():
        return jsonify(erro="Vendedor não encontrado."), 404
    qtd = db.execute("SELECT COUNT(*) FROM vendas WHERE vendedor_id=?", (vid,)).fetchone()[0]
    if qtd > 0:
        return jsonify(erro="Este vendedor já tem vendas vinculadas. Renomeie ou exclua as vendas antes."), 409
    db.execute("DELETE FROM vendedores WHERE id=?", (vid,))
    db.commit()
    return jsonify(ok=True, mensagem="Vendedor removido.", estado=montar_estado(db))


@app.route("/api/backup.json")
def api_baixar_backup():
    db = get_db()
    estado = montar_estado(db)
    estado["exportado_em"] = agora()
    data_str = estado["exportado_em"][:10]
    payload = json.dumps(estado, ensure_ascii=False, indent=2)
    return Response(
        payload,
        mimetype="application/json; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename=backup_rifa_casamento_{data_str}.json"},
    )


@app.post("/api/backup/restaurar")
def api_restaurar_backup():
    d = json_payload()
    cfg = d.get("config")
    vendedores_raw = d.get("vendedores")
    vendas_raw = d.get("vendas")
    sorteios_raw = d.get("sorteios", [])

    if not isinstance(cfg, dict) or not isinstance(vendedores_raw, list) or not isinstance(vendas_raw, list):
        return jsonify(erro="Arquivo inválido. Escolha um backup JSON gerado por este aplicativo."), 400
    if not isinstance(sorteios_raw, list):
        return jsonify(erro="Lista de sorteios inválida no backup."), 400

    titulo = re.sub(r"\s+", " ", str(cfg.get("titulo") or "")).strip()[:80] or TITULO_PADRAO
    premio_desc = re.sub(r"\s+", " ", str(cfg.get("premio_descricao") or "")).strip()[:80] or PREMIO_PADRAO
    try:
        unit_cfg = int(cfg.get("valor_unidade_centavos", VALOR_UNIDADE_PADRAO_CENTAVOS))
        meta_cfg = int(cfg.get("meta_centavos", META_PADRAO_CENTAVOS))
    except (TypeError, ValueError):
        return jsonify(erro="Valores de configuração inválidos no backup."), 400
    if unit_cfg <= 0 or meta_cfg <= 0:
        return jsonify(erro="Valor padrão e meta precisam ser maiores que zero."), 400

    vendedores_limpos, vend_ids, vend_norms = [], set(), set()
    for item in vendedores_raw:
        if not isinstance(item, dict):
            return jsonify(erro="Vendedor inválido no backup."), 400
        try:
            vid = int(item.get("id"))
        except (TypeError, ValueError):
            return jsonify(erro="ID de vendedor inválido no backup."), 400
        nome = re.sub(r"\s+", " ", str(item.get("nome") or "")).strip()[:60]
        chave = norm(nome)
        if not nome or vid <= 0 or vid in vend_ids or chave in vend_norms:
            return jsonify(erro=f"Vendedor duplicado ou inválido no backup: “{nome}”."), 400
        vend_ids.add(vid)
        vend_norms.add(chave)
        vendedores_limpos.append((vid, nome, chave, str(item.get("criado_em") or agora())))

    vendas_limpas, venda_ids = [], set()
    for item in vendas_raw:
        if not isinstance(item, dict):
            return jsonify(erro="Venda inválida no backup."), 400
        try:
            rid = int(item.get("id"))
            cid = int(item.get("compra_id"))
            valor_c = int(item.get("valor_centavos"))
        except (TypeError, ValueError):
            return jsonify(erro="Registro de venda com campos numéricos inválidos no backup."), 400
        comprador = re.sub(r"\s+", " ", str(item.get("comprador") or "")).strip()[:80]
        if not comprador or rid <= 0 or cid <= 0 or valor_c <= 0 or rid in venda_ids:
            return jsonify(erro="Registro de venda inválido ou duplicado no backup."), 400
        venda_ids.add(rid)

        vid_raw = item.get("vendedor_id")
        vend_id = int(vid_raw) if (vid_raw is not None and str(vid_raw).isdigit() and int(vid_raw) in vend_ids) else None

        vendas_limpas.append((
            rid,
            cid,
            vend_id,
            comprador,
            str(item.get("contato") or "").strip()[:60],
            valor_c,
            1 if item.get("pago", True) else 0,
            str(item.get("observacao") or "").strip()[:160],
            str(item.get("criado_em") or agora()),
        ))

    sorteios_limpos, sort_ids = [], set()
    for item in sorteios_raw:
        if not isinstance(item, dict):
            return jsonify(erro="Registro de sorteio inválido no backup."), 400
        try:
            sid = int(item.get("id"))
        except (TypeError, ValueError):
            return jsonify(erro="ID de sorteio inválido no backup."), 400
        comprador = re.sub(r"\s+", " ", str(item.get("comprador") or "")).strip()[:80]
        if not comprador or sid <= 0 or sid in sort_ids:
            return jsonify(erro="Registro de sorteio inválido no backup."), 400
        sort_ids.add(sid)

        v_id_raw = item.get("venda_id")
        v_id = int(v_id_raw) if (v_id_raw is not None and str(v_id_raw).isdigit()) else None

        sorteios_limpos.append((
            sid,
            v_id,
            comprador,
            str(item.get("vendedor") or "Sem vendedor").strip()[:60],
            str(item.get("contato") or "").strip()[:60],
            str(item.get("premio") or "").strip()[:80],
            str(item.get("sorteado_em") or agora()),
        ))

    db = get_db()
    try:
        db.execute("DELETE FROM sorteios")
        db.execute("DELETE FROM vendas")
        db.execute("DELETE FROM vendedores")

        set_config(db, "titulo", titulo)
        set_config(db, "premio_descricao", premio_desc)
        set_config(db, "valor_unidade_centavos", unit_cfg)
        set_config(db, "meta_centavos", meta_cfg)

        db.executemany(
            "INSERT INTO vendedores (id, nome, nome_norm, criado_em) VALUES (?, ?, ?, ?)",
            vendedores_limpos,
        )
        db.executemany(
            """INSERT INTO vendas
               (id, compra_id, vendedor_id, comprador, contato,
                valor_centavos, pago, observacao, criado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            vendas_limpas,
        )
        db.executemany(
            """INSERT INTO sorteios
               (id, venda_id, comprador, vendedor, contato, premio, sorteado_em)
               VALUES (?, ?, ?, ?, ?, ?, ?)""",
            sorteios_limpos,
        )
        db.commit()
    except sqlite3.Error:
        db.rollback()
        return jsonify(erro="Erro ao gravar o backup no banco de dados. Os dados anteriores foram mantidos."), 500

    return jsonify(ok=True, mensagem="Backup restaurado no banco com sucesso.", estado=montar_estado(db))


@app.post("/api/reset")
def api_reset():
    db = get_db()
    db.execute("DELETE FROM sorteios")
    db.execute("DELETE FROM vendas")
    db.commit()
    return jsonify(ok=True, mensagem="Vendas e sorteios zerados no banco.", estado=montar_estado(db))


@app.route("/exportar.csv")
def exportar_csv():
    db = get_db()
    buf = io.StringIO()
    w = csv.writer(buf, delimiter=";")
    w.writerow(["compra", "comprador", "contato", "vendedor", "valor", "pago", "observacao", "data"])
    rows = db.execute(
        """SELECT v.compra_id, v.comprador, v.contato, COALESCE(vd.nome, '') AS vendedor,
                  v.valor_centavos, v.pago, v.observacao, v.criado_em
           FROM vendas v
           LEFT JOIN vendedores vd ON vd.id = v.vendedor_id
           ORDER BY v.compra_id ASC, v.id ASC"""
    )
    for r in rows:
        w.writerow([
            r["compra_id"],
            r["comprador"],
            r["contato"],
            r["vendedor"],
            moeda_input(r["valor_centavos"]),
            "sim" if r["pago"] else "não",
            r["observacao"],
            r["criado_em"],
        ])
    return Response(
        "\ufeff" + buf.getvalue(),
        mimetype="text/csv; charset=utf-8",
        headers={"Content-Disposition": "attachment; filename=rifa_casamento.csv"},
    )


init_db()

if __name__ == "__main__":
    host = os.environ.get("RIFA_HOST", "127.0.0.1")
    port = int(os.environ.get("RIFA_PORT", "5000"))
    app.run(host=host, port=port, debug=False)