import io
import os
import re
import html
import json
import time
import uuid
import hmac
import base64
import hashlib
import secrets
import threading
from datetime import datetime, date, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extensions
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
import requests
from flask import (Flask, g, request, redirect, url_for, render_template, session,
                   flash, abort, Response)
from jinja2 import DictLoader
from markupsafe import Markup
from werkzeug.middleware.proxy_fix import ProxyFix


# =============================================================================
# CONFIGURAÇÕES GERAIS
# =============================================================================
# O usuário só é desconectado depois de ficar esse tempo (minutos) sem usar o
# sistema. Qualquer clique renova o prazo (igual ao SIGAL em Streamlit).
SESSAO_DURACAO_MINUTOS = 30
REDEFINICAO_SENHA_DURACAO_MINUTOS = 60
URL_SIGAL_ATUAL = "https://www.almoxarifadocarajas.com.br"

# Cookie do login. O nome é diferente do usado pelo Streamlit ("session")
# para as duas versões não se confundirem durante a transição.
COOKIE_SESSAO = "sigal_sessao"
# No Render (HTTPS) o cookie só trafega por conexão segura.
COOKIE_SEGURO = bool(os.environ.get("RENDER"))

# Versão do CSS: troque o número quando mudar o visual, para o navegador
# baixar o arquivo novo em vez de usar o guardado.
VERSAO_ESTILO = "6"

app = Flask(__name__)
# O Render fica na frente do Flask (proxy): isso faz o Flask enxergar o
# endereço real (https://...) para montar os links dos e-mails.
app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

SECRET_KEY = os.environ.get("SECRET_KEY")
if not SECRET_KEY:
    # Sem a variável, o sistema funciona, mas os logins caem a cada reinício.
    print("[CONFIG] ATENÇÃO: variável SECRET_KEY não definida. Usando uma chave temporária.")
    SECRET_KEY = secrets.token_hex(32)
app.config.update(
    SECRET_KEY=SECRET_KEY,
    SESSION_COOKIE_NAME="sigal_flask",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
    SESSION_COOKIE_SECURE=COOKIE_SEGURO,
    MAX_CONTENT_LENGTH=12 * 1024 * 1024,   # limite de upload (fotos)
)


# =============================================================================
# SENHAS CRIPTOGRAFADAS (mesmo formato do SIGAL em Streamlit)
# =============================================================================
# pbkdf2_sha256$iteracoes$sal$hash  - as senhas atuais continuam valendo.
PREFIXO_HASH_SENHA = "pbkdf2_sha256$"
ITERACOES_HASH_SENHA = 260000


def gerar_hash_senha(senha):
    sal = secrets.token_hex(16)
    digest = hashlib.pbkdf2_hmac("sha256", str(senha).encode("utf-8"), sal.encode("utf-8"), ITERACOES_HASH_SENHA)
    return f"{PREFIXO_HASH_SENHA}{ITERACOES_HASH_SENHA}${sal}${digest.hex()}"


def senha_esta_criptografada(valor):
    return str(valor or "").startswith(PREFIXO_HASH_SENHA)


def verificar_senha(senha_digitada, senha_banco):
    """Confere a senha digitada com o valor salvo no banco."""
    if senha_banco is None:
        return False
    senha_banco = str(senha_banco)
    if not senha_esta_criptografada(senha_banco):
        # Compatibilidade: registro ainda em texto puro.
        return hmac.compare_digest(senha_banco, str(senha_digitada))
    try:
        _, iteracoes, sal, esperado = senha_banco.split("$")
        digest = hashlib.pbkdf2_hmac("sha256", str(senha_digitada).encode("utf-8"), sal.encode("utf-8"), int(iteracoes))
        return hmac.compare_digest(digest.hex(), esperado)
    except Exception:
        return False


# Senhas fáceis demais: quem entrar com uma delas é obrigado a criar outra.
SENHAS_FRACAS_NGI = {
    "123", "1234", "12345", "123456", "1234567", "12345678", "123456789",
    "000000", "111111", "123123", "654321", "abc123", "senha", "senha123",
    "admin", "admin123", "ngi", "ngi123", "icmbio", "icmbio123", "carajas", "qwerty",
}
TAMANHO_MINIMO_SENHA_NGI = 6


def senha_fraca_ngi(senha):
    senha = str(senha or "").strip()
    return len(senha) < TAMANHO_MINIMO_SENHA_NGI or senha.lower() in SENHAS_FRACAS_NGI


def problema_nova_senha_ngi(senha, confirmacao):
    """Devolve a mensagem de erro da nova senha, ou None se estiver tudo certo."""
    senha = str(senha or "")
    if not senha or not confirmacao:
        return "Preencha os dois campos de senha."
    if senha != confirmacao:
        return "As senhas não coincidem."
    if len(senha.strip()) < TAMANHO_MINIMO_SENHA_NGI:
        return f"A senha deve ter pelo menos {TAMANHO_MINIMO_SENHA_NGI} caracteres."
    if senha.strip().lower() in SENHAS_FRACAS_NGI:
        return "Essa senha é muito fácil de adivinhar. Escolha outra."
    return None


def converter_para_horario_br(dt_utc):
    """O banco e o servidor guardam os horários em UTC; mostra em Brasília."""
    if dt_utc is None:
        return None
    return dt_utc.replace(tzinfo=ZoneInfo("UTC")).astimezone(ZoneInfo("America/Sao_Paulo"))


# =============================================================================
# BANCO DE DADOS
# =============================================================================
# Cada acesso (requisição) pega uma conexão emprestada do "pool" e devolve no
# fim. Assim a página não espera abrir conexão nova a cada clique.
def endereco_banco():
    dsn = os.environ.get("POSTGRES_URL")
    if not dsn:
        raise RuntimeError("Variável POSTGRES_URL não configurada.")
    return dsn


_pool = None
_pool_trava = threading.Lock()
_ultimo_uso_conexao = {}
_banco_pronto = False
_banco_trava = threading.Lock()


def pool_conexoes():
    global _pool
    if _pool is None:
        with _pool_trava:
            if _pool is None:
                maximo = int(os.environ.get("DB_POOL_MAX", "6"))
                _pool = ThreadedConnectionPool(1, maximo, endereco_banco(), connect_timeout=10)
    return _pool


def db():
    """Conexão desta requisição (aberta só quando alguma consulta precisa)."""
    if "db" not in g:
        pool = pool_conexoes()
        for tentativa in range(2):
            conexao = pool.getconn()
            try:
                # Conexão parada há mais de 30 s pode ter caído: testa antes de usar.
                if conexao.closed or time.monotonic() - _ultimo_uso_conexao.get(id(conexao), 0) > 30:
                    with conexao.cursor() as teste:
                        teste.execute("SELECT 1;")
                    conexao.rollback()
            except Exception:
                pool.putconn(conexao, close=True)
                if tentativa:
                    raise
                continue
            g.db = conexao
            break
    return g.db


@app.teardown_appcontext
def devolver_conexao(_erro):
    conexao = g.pop("db", None)
    if conexao is None:
        return
    descartar = bool(conexao.closed)
    try:
        if not descartar and conexao.info.transaction_status != psycopg2.extensions.TRANSACTION_STATUS_IDLE:
            conexao.rollback()   # nada fica pela metade
    except Exception:
        descartar = True
    if descartar:
        _ultimo_uso_conexao.pop(id(conexao), None)
    else:
        _ultimo_uso_conexao[id(conexao)] = time.monotonic()
    pool_conexoes().putconn(conexao, close=descartar)


def consultar(sql, parametros=()):
    """Lista de linhas; cada linha é um dicionário {coluna: valor}."""
    with db().cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(sql, parametros)
        return cursor.fetchall()


def consultar_um(sql, parametros=()):
    with db().cursor(cursor_factory=RealDictCursor) as cursor:
        cursor.execute(sql, parametros)
        return cursor.fetchone()


def executar(sql, parametros=()):
    """Grava sem confirmar: chame db().commit() no fim da operação."""
    with db().cursor() as cursor:
        cursor.execute(sql, parametros)
        return cursor.rowcount


# -----------------------------------------------------------------------------
# Criação/atualização das tabelas (o mesmo código do SIGAL em Streamlit).
# Tudo é "IF NOT EXISTS": rodar de novo não apaga nem duplica nada.
# -----------------------------------------------------------------------------
def inicializar_banco_automatico(conn):
    cursor = conn.cursor()

    # Tabela de controle de inicialização única
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS config_sistema (
            chave TEXT PRIMARY KEY,
            valor TEXT
        );
    """)

    # 1. Tabela de usuários
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS usuarios (
            nome TEXT,
            email TEXT PRIMARY KEY,
            senha TEXT,
            perfil TEXT
        );
    """)

    # 2. Tabela de produtos (Almoxarifado Geral)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS produtos (
            codigo TEXT PRIMARY KEY,
            item TEXT,
            quantidade INTEGER,
            categoria TEXT,
            valor_unitario REAL
        );
    """)

    # 3. Tabela de coordenações
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS coordenacoes (
            sigla TEXT PRIMARY KEY,
            nome TEXT
        );
    """)

    # 4. Tabela de categorias
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categorias (
            nome TEXT PRIMARY KEY
        );
    """)

    # 5. Tabela de movimentações (Almoxarifado Geral)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS movimentacoes (
            id SERIAL PRIMARY KEY,
            data TEXT,
            tipo TEXT,
            codigo TEXT,
            item TEXT,
            quantidade INTEGER,
            responsavel TEXT,
            coordenacao TEXT
        );
    """)

    # =========================================================================
    # NOVAS TABELAS PARA O MÓDULO INDEPENDENTE DE EMPRÉSTIMOS
    # =========================================================================
    # 6. Tabela de Itens de Empréstimo (Catálogo exclusivo)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS emprestimo_itens (
            id SERIAL PRIMARY KEY,
            codigo TEXT UNIQUE,
            item TEXT NOT NULL,
            quantidade_total INTEGER NOT NULL DEFAULT 1,
            quantidade_disponivel INTEGER NOT NULL DEFAULT 1,
            observacao TEXT
        );
    """)

    cursor.execute("ALTER TABLE emprestimo_itens ADD COLUMN IF NOT EXISTS foto BYTEA;")

    # 7. Tabela de Registros de Empréstimos e Devoluções
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS emprestimo_registros (
            id SERIAL PRIMARY KEY,
            item_id INTEGER REFERENCES emprestimo_itens(id),
            item_nome TEXT NOT NULL,
            quantidade INTEGER NOT NULL,
            pessoa TEXT NOT NULL,
            coordenacao TEXT NOT NULL,
            data_retirada DATE NOT NULL,
            data_prevista DATE NOT NULL,
            data_devolucao DATE,
            status TEXT NOT NULL DEFAULT 'EMPRESTADO', -- 'EMPRESTADO' ou 'DEVOLVIDO'
            responsavel_devolucao TEXT
        );
    """)

    # =========================================================================
    # NOVA TABELA PARA O MÓDULO DE SOLICITAÇÕES (USUÁRIO / ADMINISTRADOR)
    # =========================================================================
    # 8. Tabela de Solicitações (nome exclusivo para não colidir com uma
    # tabela "solicitacoes" pré-existente no banco, de outra origem/schema)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS solicitacoes_almoxarifado (
            id SERIAL PRIMARY KEY,
            tipo TEXT NOT NULL, -- 'MATERIAL' ou 'EMPRESTIMO'
            referencia_codigo TEXT,
            item_nome TEXT NOT NULL,
            quantidade INTEGER NOT NULL,
            solicitante_nome TEXT NOT NULL,
            solicitante_email TEXT NOT NULL,
            coordenacao TEXT,
            data_solicitacao TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP,
            data_retirada DATE,
            data_prevista DATE,
            atividade_associada TEXT,
            status TEXT NOT NULL DEFAULT 'PENDENTE', -- 'PENDENTE', 'APROVADA' ou 'REJEITADA'
            data_decisao TIMESTAMP,
            aprovador TEXT,
            observacao TEXT
        );
    """)

    # Migração idempotente: garante as colunas novas em bancos que já tinham
    # a tabela 'solicitacoes_almoxarifado' criada em uma versão anterior.
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS data_retirada DATE;")
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS atividade_associada TEXT;")
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS justificativa_rejeicao TEXT;")
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS lote_id TEXT;")
    # Quanto do material aprovado voltou ao almoxarifado (sobra devolvida).
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS quantidade_devolvida INTEGER NOT NULL DEFAULT 0;")

    # Colunas para o lembrete automático de devolução em atraso
    cursor.execute("ALTER TABLE emprestimo_registros ADD COLUMN IF NOT EXISTS email_pessoa TEXT;")
    cursor.execute("ALTER TABLE emprestimo_registros ADD COLUMN IF NOT EXISTS ultimo_lembrete_enviado DATE;")

    # =========================================================================
    # NOVO MÓDULO: MATERIAIS BRIGADA (estoque separado, acesso restrito)
    # =========================================================================
    cursor.execute("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS coordenacao TEXT;")
    # Backups automáticos diários (guarda os 7 mais recentes)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS backups_sistema (
            id SERIAL PRIMARY KEY,
            criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
            arquivo BYTEA,
            tabelas INTEGER,
            registros INTEGER,
            enviado_para TEXT,
            situacao_email TEXT
        );
    """)
    # Marca quem precisa trocar a senha no próximo acesso (senha fraca).
    cursor.execute("ALTER TABLE usuarios ADD COLUMN IF NOT EXISTS trocar_senha BOOLEAN DEFAULT FALSE;")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS produtos_brigada (
            codigo TEXT PRIMARY KEY,
            item TEXT,
            quantidade INTEGER,
            categoria TEXT,
            valor_unitario REAL
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS movimentacoes_brigada (
            id SERIAL PRIMARY KEY,
            data TEXT,
            tipo TEXT,
            codigo TEXT,
            item TEXT,
            quantidade INTEGER,
            responsavel TEXT,
            coordenacao TEXT
        );
    """)

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categorias_brigada (
            nome TEXT PRIMARY KEY
        );
    """)

    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS origem_estoque TEXT DEFAULT 'GERAL';")

    # =========================================================================
    # NOVO MÓDULO: MATERIAIS PESQUISA (estoque separado, acesso restrito à COLMOP)
    # =========================================================================
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS produtos_pesquisa (
            codigo TEXT PRIMARY KEY,
            item TEXT,
            quantidade INTEGER,
            categoria TEXT,
            valor_unitario REAL
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS movimentacoes_pesquisa (
            id SERIAL PRIMARY KEY,
            data TEXT,
            tipo TEXT,
            codigo TEXT,
            item TEXT,
            quantidade INTEGER,
            responsavel TEXT,
            coordenacao TEXT
        );
    """)
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS categorias_pesquisa (
            nome TEXT PRIMARY KEY
        );
    """)

    # =========================================================================
    # NOVO MÓDULO: LIVROS E PRODUTOS (com foto obrigatória)
    # =========================================================================
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS produtos_livros (
            codigo TEXT PRIMARY KEY,
            titulo TEXT NOT NULL,
            tipo TEXT,
            quantidade INTEGER NOT NULL DEFAULT 0,
            foto BYTEA
        );
    """)

    cursor.execute("ALTER TABLE produtos_livros ALTER COLUMN foto DROP NOT NULL;")

    cursor.execute("""
        CREATE TABLE IF NOT EXISTS movimentacoes_livros (
            id SERIAL PRIMARY KEY,
            data TEXT,
            tipo TEXT,
            codigo TEXT,
            titulo TEXT,
            quantidade INTEGER,
            responsavel TEXT,
            coordenacao TEXT
        );
    """)

    # =========================================================================
    # NOVA TABELA: CONTROLE DE EQUIPAMENTOS EMPRESTADOS (notebooks, desktops,
    # acessórios atribuídos por tempo indeterminado - módulo admin)
    # =========================================================================
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS equipamentos_emprestados (
            id SERIAL PRIMARY KEY,
            nome_item TEXT NOT NULL,
            marca_modelo TEXT,
            numero_serie TEXT,
            patrimonio TEXT,
            solicitante_usuario TEXT NOT NULL,
            coordenacao TEXT,
            data_retirada DATE,
            data_prevista_devolucao TEXT,
            status TEXT NOT NULL DEFAULT 'Em uso',
            observacao TEXT,
            data_devolucao DATE,
            criado_em TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP
        );
    """)
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS termo_aceito BOOLEAN NOT NULL DEFAULT FALSE;")
    cursor.execute("ALTER TABLE solicitacoes_almoxarifado ADD COLUMN IF NOT EXISTS data_aceite_termo TIMESTAMP;")

    # =========================================================================
    # NOVA TABELA: SESSÕES DE LOGIN ATIVAS (mantém o login após atualizar a
    # página / F5; a sessão só expira de fato após período de inatividade)
    # =========================================================================
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS sessoes_login (
            token TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            nome TEXT NOT NULL,
            perfil TEXT NOT NULL,
            expira_em TIMESTAMP NOT NULL
        );
    """)

    # =========================================================================
    # NOVA TABELA: TOKENS DE REDEFINIÇÃO DE SENHA (link único enviado por e-mail)
    # =========================================================================
    cursor.execute("""
        CREATE TABLE IF NOT EXISTS recuperacoes_senha (
            token TEXT PRIMARY KEY,
            email TEXT NOT NULL,
            expira_em TIMESTAMP NOT NULL,
            usado BOOLEAN NOT NULL DEFAULT FALSE
        );
    """)

    conn.commit()

    # Verifica se a carga inicial (seed) já foi realizada no passado
    cursor.execute("SELECT valor FROM config_sistema WHERE chave = 'seed_inicial';")
    seed_realizado = cursor.fetchone()

    if not seed_realizado:
        # Inserção inicial única de Usuários
        cursor.execute("SELECT COUNT(*) FROM usuarios;")
        if cursor.fetchone()[0] == 0:
            cursor.execute("""
                INSERT INTO usuarios (nome, email, senha, perfil) 
                VALUES ('Administrador Padrão', 'admin@ngi.com', '123', 'Administrador');
            """)

        # Inserção inicial única de Produtos
        cursor.execute("SELECT COUNT(*) FROM produtos;")
        if cursor.fetchone()[0] == 0:
            produtos_iniciais = [
                ("001", "Capacete de Segurança", 15, "EPI", 45.00),
                ("002", "Resma Papel A4", 0, "Material de Escritório", 28.50),
                ("003", "Luva de Raspa", 50, "EPI", 12.00)
            ]
            cursor.executemany("INSERT INTO produtos VALUES (%s, %s, %s, %s, %s);", produtos_iniciais)

        # Inserção inicial única de Coordenações
        cursor.execute("SELECT COUNT(*) FROM coordenacoes;")
        if cursor.fetchone()[0] == 0:
            cursor.executemany("INSERT INTO coordenacoes VALUES (%s, %s);", [
                ("COTEC", "Coordenação Técnica"),
                ("COLOG", "Coordenação de Logística")
            ])

        # Inserção inicial única de Categorias
        cursor.execute("SELECT COUNT(*) FROM categorias;")
        if cursor.fetchone()[0] == 0:
            cat_iniciais = [("EPI",), ("Material de Escritório",), ("Informática",), ("Limpeza",), ("Copa",)]
            cursor.executemany("INSERT INTO categorias VALUES (%s);", cat_iniciais)

        # Marca no banco que o seed inicial já foi finalizado
        cursor.execute("INSERT INTO config_sistema (chave, valor) VALUES ('seed_inicial', 'true');")
        conn.commit()

    # Migração única: criptografa as senhas que ainda estão em texto puro.
    cursor.execute("SELECT email, senha FROM usuarios WHERE senha IS NOT NULL AND senha NOT LIKE 'pbkdf2_sha256$%%';")
    for email_migrar, senha_migrar in cursor.fetchall():
        cursor.execute("UPDATE usuarios SET senha = %s WHERE email = %s;", (gerar_hash_senha(senha_migrar), email_migrar))
    conn.commit()

    # Índices: deixam rápidas as consultas mais usadas (pendentes, minhas
    # solicitações, empréstimos em aberto, sessões). Criados uma única vez.
    for comando_indice in [
        "CREATE INDEX IF NOT EXISTS idx_sol_status ON solicitacoes_almoxarifado (status);",
        "CREATE INDEX IF NOT EXISTS idx_sol_email ON solicitacoes_almoxarifado (solicitante_email);",
        "CREATE INDEX IF NOT EXISTS idx_sol_lote ON solicitacoes_almoxarifado (lote_id);",
        "CREATE INDEX IF NOT EXISTS idx_emp_reg_item_status ON emprestimo_registros (item_id, status);",
        "CREATE INDEX IF NOT EXISTS idx_usuarios_email_lower ON usuarios (LOWER(email));",
        "CREATE INDEX IF NOT EXISTS idx_sessoes_expira ON sessoes_login (expira_em);",
    ]:
        cursor.execute(comando_indice)
    conn.commit()
    cursor.close()


def garantir_banco():
    """Roda a criação das tabelas uma vez por servidor (na primeira visita)."""
    global _banco_pronto
    if _banco_pronto:
        return
    with _banco_trava:
        if _banco_pronto:
            return
        conexao = psycopg2.connect(endereco_banco(), connect_timeout=10)
        try:
            with conexao.cursor() as trava:
                # Se dois servidores sobem juntos, um espera o outro terminar.
                trava.execute("SELECT pg_advisory_lock(684217904);")
            conexao.commit()
            try:
                inicializar_banco_automatico(conexao)
            finally:
                with conexao.cursor() as trava:
                    trava.execute("SELECT pg_advisory_unlock(684217904);")
                conexao.commit()
        finally:
            conexao.close()
        _banco_pronto = True
    iniciar_rotinas()


# =============================================================================
# E-MAIL (API HTTP da Resend - igual ao SIGAL em Streamlit)
# =============================================================================
RESEND_API_KEY = os.environ.get("RESEND_API_KEY", "")
RESEND_REMETENTE = os.environ.get("RESEND_FROM_EMAIL", "")


def _gerar_texto_simples(corpo_html):
    """Versão em texto puro do e-mail (ajuda a não cair no spam)."""
    texto = re.sub(r"<br\s*/?>", "\n", corpo_html)
    texto = re.sub(r"</p>", "\n\n", texto)
    texto = re.sub(r"<[^>]+>", "", texto)
    return texto.replace("&nbsp;", " ").strip()


def enviar_email_notificacao(destinatario, assunto, corpo_html, anexos=None):
    if not RESEND_API_KEY or not RESEND_REMETENTE or not destinatario:
        print(f"[EMAIL] Envio ignorado - Resend não configurado ou destinatário vazio (destino={destinatario})")
        return False, "Envio de e-mail não configurado no sistema (variáveis RESEND_API_KEY / RESEND_FROM_EMAIL ausentes)."
    try:
        corpo_html_completo = f"""
        <div style="font-family: Arial, Helvetica, sans-serif; max-width: 560px; margin: 0 auto; color: #1a1a1a;">
            <div style="background-color: #147746; padding: 18px 24px; border-radius: 8px 8px 0 0;">
                <h2 style="color: #ffffff; margin: 0; font-size: 17px; font-weight: 600;">Gestão de Almoxarifado NGI Carajás</h2>
            </div>
            <div style="padding: 24px; border: 1px solid #e5e5e5; border-top: none; font-size: 14px; line-height: 1.5;">
                {corpo_html}
            </div>
            <div style="padding: 16px 24px; font-size: 11px; color: #888888; line-height: 1.5;">
                <p style="margin: 0 0 4px 0;">Este é um e-mail automático do Sistema de Gestão de Almoxarifado. Por favor, não responda a esta mensagem.</p>
                <p style="margin: 0;">ICMBio - Instituto Chico Mendes de Conservação da Biodiversidade | NGI Carajás</p>
            </div>
        </div>
        """
        resposta = requests.post(
            "https://api.resend.com/emails",
            headers={"Authorization": f"Bearer {RESEND_API_KEY}", "Content-Type": "application/json"},
            json={
                "from": RESEND_REMETENTE,
                "to": [destinatario],
                "subject": assunto,
                "html": corpo_html_completo,
                "text": _gerar_texto_simples(corpo_html_completo),
                **({"attachments": [
                    {"filename": nome, "content": base64.b64encode(conteudo).decode("utf-8")}
                    for nome, conteudo in anexos
                ]} if anexos else {}),
            },
            timeout=60 if anexos else 10,
        )
        if resposta.status_code in (200, 201):
            print(f"[EMAIL] Enviado para {destinatario} - Assunto: {assunto}")
            return True, None
        print(f"[EMAIL] ERRO ao enviar para {destinatario}: {resposta.status_code} - {resposta.text}")
        return False, f"HTTP {resposta.status_code}: {resposta.text}"
    except Exception as erro:
        print(f"[EMAIL] ERRO ao enviar para {destinatario}: {erro!r}")
        return False, str(erro)


# =============================================================================
# SEGURANÇA DOS FORMULÁRIOS (CSRF)
# =============================================================================
# Todo formulário leva um código secreto da sessão. Um site de fora não
# consegue enviar formulários "em nome" de quem está logado.
def csrf_token():
    if "_csrf" not in session:
        session["_csrf"] = secrets.token_hex(16)
    return session["_csrf"]


app.jinja_env.globals["csrf_token"] = csrf_token


@app.before_request
def antes_de_cada_acesso():
    if request.endpoint in ("static", "estilo", "script"):
        return
    garantir_banco()
    if "_retorno" in session:
        g.retorno = session.pop("_retorno")
    if request.method == "POST":
        enviado = request.form.get("_csrf", "")
        if not enviado or not hmac.compare_digest(enviado, session.get("_csrf", "")):
            flash("A página ficou aberta por muito tempo. Tente de novo.", "erro")
            return redirect(request.url)


# =============================================================================
# LOGIN E SESSÃO
# =============================================================================
# A sessão fica na tabela sessoes_login (a mesma do Streamlit) e o navegador
# guarda só o código (token) num cookie protegido.
def usuario_atual():
    """Dados de quem está logado, ou None. Consulta o banco uma vez por clique."""
    if "usuario" in g:
        return g.usuario
    g.usuario = None
    token = request.cookies.get(COOKIE_SESSAO)
    if not token:
        return None
    linha = consultar_um("""
        SELECT s.token, s.email, s.nome, s.perfil, s.expira_em,
               u.coordenacao, COALESCE(u.trocar_senha, FALSE) AS trocar_senha
        FROM sessoes_login s
        LEFT JOIN usuarios u ON LOWER(u.email) = LOWER(s.email)
        WHERE s.token = %s;
    """, (token,))
    agora = datetime.now()
    if not linha:
        g.apagar_cookie = True
        return None
    if linha["expira_em"] <= agora:
        executar("DELETE FROM sessoes_login WHERE token = %s;", (token,))
        db().commit()
        g.apagar_cookie = True
        return None
    # Renova o prazo no máximo a cada 5 minutos (evita gravar a cada clique).
    if linha["expira_em"] - agora < timedelta(minutes=SESSAO_DURACAO_MINUTOS - 5):
        executar("UPDATE sessoes_login SET expira_em = %s WHERE token = %s;",
                 (agora + timedelta(minutes=SESSAO_DURACAO_MINUTOS), token))
        db().commit()
        g.renovar_cookie = token
    linha["coordenacao_normalizada"] = (linha.get("coordenacao") or "").strip().upper()
    linha["admin"] = linha["perfil"] != "Usuário Comum"
    g.usuario = linha
    return linha


def definir_cookie_sessao(resposta, token):
    resposta.set_cookie(COOKIE_SESSAO, token, max_age=SESSAO_DURACAO_MINUTOS * 60,
                        httponly=True, samesite="Lax", secure=COOKIE_SEGURO)


@app.after_request
def depois_de_cada_acesso(resposta):
    if g.get("apagar_cookie"):
        resposta.delete_cookie(COOKIE_SESSAO)
    elif g.get("renovar_cookie"):
        definir_cookie_sessao(resposta, g.renovar_cookie)
    if g.get("usuario") and "Cache-Control" not in resposta.headers:
        # Depois de sair, o botão "voltar" do navegador não mostra dados.
        resposta.headers["Cache-Control"] = "no-store"
    return resposta


def login_obrigatorio(somente_admin=False):
    """Decorador das telas internas: exige login (e perfil, se pedido)."""
    def decorador(funcao):
        @wraps(funcao)
        def interna(*args, **kwargs):
            usuario = usuario_atual()
            if not usuario:
                return redirect(url_for("login", proximo=request.full_path if request.method == "GET" else None))
            if usuario["trocar_senha"] and request.endpoint != "trocar_senha":
                return redirect(url_for("trocar_senha"))
            if somente_admin and not usuario["admin"]:
                flash("Essa tela é só para administradores.", "erro")
                return redirect(url_for("inicio"))
            return funcao(*args, **kwargs)
        return interna
    return decorador


def destino_seguro(endereco):
    """Só aceita voltar para uma página do próprio sistema."""
    if endereco and endereco.startswith("/") and not endereco.startswith("//"):
        return endereco
    return None


# =============================================================================
# MENU LATERAL (mesmos itens e ícones do SIGAL em Streamlit)
# =============================================================================
# (texto, rota, ícone Material Symbols)
MENU_ADMIN = [
    ("Painel Geral", "painel", "grid_view"),
    ("Materiais Disponíveis", "materiais", "inventory_2"),
    ("Empréstimo de Material", "emprestimos", "sync"),
    ("Materiais Brigada", "brigada", "local_fire_department"),
    ("Materiais Pesquisa", "pesquisa", "travel_explore"),
    ("Livros e Produtos", "livros", "menu_book"),
    ("Movimentação de Estoque", "movimentacao", "swap_horiz"),
    ("Solicitações", "solicitacoes", "notifications"),
    ("Relatórios", "relatorios", "bar_chart"),
]
MENU_CADASTROS = [
    ("Produtos", "cad_produtos"),
    ("Categorias", "cad_categorias"),
    ("Coordenações", "cad_coordenacoes"),
    ("Usuários", "cad_usuarios"),
]


def menu_do_usuario(usuario):
    """Itens do menu conforme o perfil (Brigada e Pesquisa só para quem é de lá)."""
    if usuario["admin"]:
        return MENU_ADMIN
    itens = [
        ("Materiais Disponíveis", "materiais", "inventory_2"),
        ("Empréstimo de Material", "emprestimos", "sync"),
        ("Livros e Produtos", "livros", "menu_book"),
    ]
    if usuario["coordenacao_normalizada"] == "BRIGADA":
        itens.append(("Materiais Brigada", "brigada", "local_fire_department"))
    if usuario["coordenacao_normalizada"] == "COLMOP":
        itens.append(("Materiais Pesquisa", "pesquisa", "travel_explore"))
    itens.append(("Minhas Solicitações", "minhas_solicitacoes", "history"))
    return itens


def contar_pendentes():
    try:
        return int(consultar_um("SELECT COUNT(DISTINCT COALESCE(lote_id, id::text)) AS total FROM solicitacoes_almoxarifado WHERE status = 'PENDENTE';")["total"])
    except Exception:
        db().rollback()
        return 0


@app.context_processor
def dados_do_layout():
    """Variáveis que todas as telas internas usam (menu, nome, badge)."""
    usuario = g.get("usuario")
    if not usuario:
        return {}
    nome = str(usuario["nome"] or "")
    return {
        "usuario": usuario,
        "iniciais": "".join(p[0] for p in nome.split()[:2]).upper(),
        "menu_itens": menu_do_usuario(usuario),
        "menu_cadastros": MENU_CADASTROS if usuario["admin"] else [],
        "total_pendentes": contar_pendentes() if usuario["admin"] else 0,
        "url_sigal_atual": URL_SIGAL_ATUAL,
    }


# =============================================================================
# FORMATAÇÃO (filtros usados nas telas)
# =============================================================================
@app.template_filter("moeda")
def filtro_moeda(valor):
    try:
        return "R$ " + format(float(valor or 0), ",.2f").replace(",", "_").replace(".", ",").replace("_", ".")
    except (TypeError, ValueError):
        return "R$ 0,00"


@app.template_filter("numero")
def filtro_numero(valor):
    try:
        return format(int(valor or 0), ",").replace(",", ".")
    except (TypeError, ValueError):
        return "0"


@app.template_filter("data_br")
def filtro_data_br(valor):
    if not valor:
        return "-"
    return valor.strftime("%d/%m/%Y") if hasattr(valor, "strftime") else str(valor)


@app.template_filter("data_iso")
def filtro_data_iso(valor):
    return valor.isoformat() if hasattr(valor, "isoformat") else str(valor or "")


# =============================================================================
# ÍCONES (desenhados aqui mesmo, sem depender de fonte da internet)
# =============================================================================
# Uso nas telas: {{ icone('sync') }}. Cada valor é o desenho (SVG 24x24).
ICONES = {
    "grid_view": '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
    "inventory_2": '<rect x="3" y="4" width="18" height="5" rx="1"/><path d="M5 9v10a1 1 0 0 0 1 1h12a1 1 0 0 0 1-1V9"/><path d="M10 13h4"/>',
    "sync": '<path d="M20 11a8 8 0 0 0-14.3-4.9L4 8"/><path d="M4 3v5h5"/><path d="M4 13a8 8 0 0 0 14.3 4.9L20 16"/><path d="M20 21v-5h-5"/>',
    "local_fire_department": '<path d="M12 3c1 3 5 5 5 10a5 5 0 0 1-10 0c0-2 1-3.5 2-4.5 0 2 1 3 2 3 0-3-1-5 1-8.5Z"/>',
    "travel_explore": '<circle cx="11" cy="11" r="7"/><path d="M4 11h14M11 4c2 2 3 4.5 3 7s-1 5-3 7c-2-2-3-4.5-3-7s1-5 3-7Z"/><path d="m21 21-4.5-4.5"/>',
    "menu_book": '<path d="M12 6c-2-1.5-5-2-8-1.5v14c3-.5 6 0 8 1.5 2-1.5 5-2 8-1.5v-14c-3-.5-6 0-8 1.5Z"/><path d="M12 6v14"/>',
    "swap_horiz": '<path d="M4 8h15l-4-4"/><path d="M20 16H5l4 4"/>',
    "notifications": '<path d="M6 16v-5a6 6 0 0 1 12 0v5l1.5 2h-15Z"/><path d="M10 20a2 2 0 0 0 4 0"/>',
    "bar_chart": '<path d="M5 20v-9M12 20V5M19 20v-7"/>',
    "format_list_bulleted": '<path d="M9 6h11M9 12h11M9 18h11"/><circle cx="4.5" cy="6" r=".8"/><circle cx="4.5" cy="12" r=".8"/><circle cx="4.5" cy="18" r=".8"/>',
    "history": '<path d="M4 12a8 8 0 1 0 2.3-5.7L4 8.5"/><path d="M4 4v4.5h4.5"/><path d="M12 8v4l3 2"/>',
    "logout": '<path d="M14 4h4a2 2 0 0 1 2 2v12a2 2 0 0 1-2 2h-4"/><path d="m10 16-4-4 4-4"/><path d="M6 12h10"/>',
    "expand_more": '<path d="m6 9 6 6 6-6"/>',
    "menu": '<path d="M4 6h16M4 12h16M4 18h16"/>',
    "check_circle": '<circle cx="12" cy="12" r="9"/><path d="m8 12 3 3 5-6"/>',
    "error": '<circle cx="12" cy="12" r="9"/><path d="M12 7v6M12 16.5v.5"/>',
    "chevron_right": '<path d="m9 6 6 6-6 6"/>',
    "warning": '<path d="m10.3 4-8 14a2 2 0 0 0 1.7 3h16a2 2 0 0 0 1.7-3l-8-14a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 4h.01"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M17 6l3 3M15 8l2 2"/>',
    "lock": '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
    "relogio": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
    "cart": '<circle cx="9" cy="20" r="1.3"/><circle cx="18" cy="20" r="1.3"/><path d="M2 3h3l2.6 12.2a1.5 1.5 0 0 0 1.5 1.2h8.6a1.5 1.5 0 0 0 1.5-1.1L21 8H6"/>',
    "plus": '<path d="M12 5v14M5 12h14"/>',
    "tag": '<path d="M3 12V4a1 1 0 0 1 1-1h8l9 9-9 9-9-9Z"/><circle cx="8" cy="8" r="1.5"/>',
    "entrada": '<path d="M12 3v12m-5-5 5 5 5-5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    "saida": '<path d="M12 15V3m-5 5 5-5 5 5"/><path d="M4 17v2a2 2 0 0 0 2 2h12a2 2 0 0 0 2-2v-2"/>',
    "devolucao": '<path d="M9 14 4 9l5-5"/><path d="M4 9h10.5a5.5 5.5 0 0 1 0 11H11"/>',
    "edit": '<path d="M4 20h4L19 9l-4-4L4 16v4Z"/><path d="m14 6 4 4"/>',
    "trash": '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>',
    "send": '<path d="M21 3 10 14"/><path d="m21 3-7 18-4-7-7-4 18-7Z"/>',
    "download": '<path d="M12 4v11m-5-5 5 5 5-5"/><path d="M5 20h14"/>',
    "open_in_new": '<path d="M14 4h6v6"/><path d="M20 4 11 13"/><path d="M18 14v5a1 1 0 0 1-1 1H5a1 1 0 0 1-1-1V7a1 1 0 0 1 1-1h5"/>',
}


@app.template_global("icone")
def icone(nome, classe=""):
    desenho = ICONES.get(nome, ICONES["info"])
    return Markup(f'<svg class="icone {classe}" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" '
                  f'stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">{desenho}</svg>')


# =============================================================================
# ROTAS: ARQUIVOS DE APOIO
# =============================================================================
@app.route("/estilo.css")
def estilo():
    """O CSS é baixado uma vez e fica guardado no navegador (carrega mais rápido)."""
    resposta = Response(CSS_SIGAL, mimetype="text/css")
    resposta.headers["Cache-Control"] = "public, max-age=604800"
    return resposta


@app.route("/favicon.ico")
def favicon():
    return redirect(url_for("static", filename="favicon.png"), code=301)


@app.route("/saude")
def saude():
    """Usado pelo Render para saber se o sistema está no ar."""
    return {"status": "ok"}


# =============================================================================
# ROTAS: LOGIN, SAIR E SENHAS
# =============================================================================
@app.route("/")
def inicio():
    # Links antigos de redefinição de senha (".../?reset=...") continuam valendo.
    if request.args.get("reset"):
        return redirect(url_for("redefinir_senha", token=request.args["reset"]))
    usuario = usuario_atual()
    if not usuario:
        return redirect(url_for("login"))
    return redirect(url_for("painel" if usuario["admin"] else "materiais"))


@app.route("/login", methods=["GET", "POST"])
def login():
    if usuario_atual():
        return redirect(url_for("inicio"))
    proximo = destino_seguro(request.values.get("proximo"))
    email_digitado = ""
    if request.method == "POST":
        email_digitado = request.form.get("usuario", "").strip()
        senha = request.form.get("senha", "").strip()
        if not email_digitado or not senha:
            flash("Por favor, preencha todos os campos!", "erro")
        else:
            usuario = consultar_um(
                "SELECT nome, senha, perfil, email, coordenacao FROM usuarios WHERE LOWER(email) = %s;",
                (email_digitado.lower(),))
            if not usuario:
                flash("Usuário ou E-mail não cadastrado!", "erro")
            elif not verificar_senha(senha, usuario["senha"]):
                flash("Senha incorreta!", "erro")
            else:
                if not senha_esta_criptografada(usuario["senha"]):
                    # Senha antiga em texto puro: criptografa no primeiro login.
                    executar("UPDATE usuarios SET senha = %s WHERE email = %s;", (gerar_hash_senha(senha), usuario["email"]))
                # Senha fraca (ex.: 123): obriga a criar uma nova antes de usar o sistema.
                executar("UPDATE usuarios SET trocar_senha = %s WHERE email = %s;", (senha_fraca_ngi(senha), usuario["email"]))
                token = str(uuid.uuid4())
                executar("""
                    INSERT INTO sessoes_login (token, email, nome, perfil, expira_em)
                    VALUES (%s, %s, %s, %s, %s);
                """, (token, usuario["email"], usuario["nome"], usuario["perfil"],
                      datetime.now() + timedelta(minutes=SESSAO_DURACAO_MINUTOS)))
                # Aproveita para apagar sessões vencidas há mais de um dia.
                executar("DELETE FROM sessoes_login WHERE expira_em < %s;", (datetime.now() - timedelta(days=1),))
                db().commit()
                resposta = redirect(proximo or url_for("inicio"))
                definir_cookie_sessao(resposta, token)
                return resposta
    return render_template("login.html", email_digitado=email_digitado, proximo=proximo or "")


@app.route("/sair")
def sair():
    token = request.cookies.get(COOKIE_SESSAO)
    if token:
        executar("DELETE FROM sessoes_login WHERE token = %s;", (token,))
        db().commit()
    resposta = redirect(url_for("login"))
    resposta.delete_cookie(COOKIE_SESSAO)
    session.clear()
    return resposta


@app.route("/esqueci-a-senha", methods=["GET", "POST"])
def esqueci_senha():
    if request.method == "POST":
        email = request.form.get("email", "").strip().lower()
        if not email:
            flash("Por favor, digite um e-mail válido.", "aviso")
        else:
            usuario = consultar_um("SELECT nome FROM usuarios WHERE LOWER(email) = %s;", (email,))
            if not usuario:
                flash("Este e-mail não foi encontrado no sistema.", "erro")
            else:
                token = str(uuid.uuid4())
                executar("INSERT INTO recuperacoes_senha (token, email, expira_em, usado) VALUES (%s, %s, %s, FALSE);",
                         (token, email, datetime.now() + timedelta(minutes=REDEFINICAO_SENHA_DURACAO_MINUTOS)))
                db().commit()
                link = request.url_root.rstrip("/") + url_for("redefinir_senha", token=token)
                sucesso, erro = enviar_email_notificacao(
                    email, "Redefinição de Senha - Sistema de Almoxarifado NGI Carajás", f"""
                    <p>Olá, {html.escape(usuario['nome'])},</p>
                    <p>Recebemos uma solicitação para redefinir a senha da sua conta no Sistema de Gestão de Almoxarifado.</p>
                    <p>Para criar sua nova senha, clique no botão abaixo:</p>
                    <p style="text-align: center; margin: 24px 0;">
                        <a href="{link}" style="background-color: #147746; color: #ffffff; padding: 12px 28px; border-radius: 6px; text-decoration: none; font-weight: 600; display: inline-block;">Criar Nova Senha</a>
                    </p>
                    <p>Ou copie e cole este link no seu navegador:<br>{link}</p>
                    <p>Este link é válido por {REDEFINICAO_SENHA_DURACAO_MINUTOS} minutos. Se você não solicitou essa redefinição, pode ignorar este e-mail com segurança.</p>
                    """)
                if sucesso:
                    flash(f"Enviamos um link de redefinição de senha para {email}.", "sucesso")
                else:
                    flash(f"Erro ao tentar enviar o e-mail: {erro}", "erro")
    return render_template("esqueci_senha.html")


@app.route("/redefinir-senha/<token>", methods=["GET", "POST"])
def redefinir_senha(token):
    registro = consultar_um("SELECT email, expira_em, usado FROM recuperacoes_senha WHERE token = %s;", (token,))
    problema = None
    if not registro:
        problema = "Link de redefinição inválido."
    elif registro["usado"]:
        problema = "Este link já foi utilizado. Solicite um novo."
    elif registro["expira_em"] <= datetime.now():
        problema = "Este link expirou. Solicite um novo."
    if problema:
        return render_template("redefinir_senha.html", problema=problema, email=None, token=token)
    if request.method == "POST":
        erro = problema_nova_senha_ngi(request.form.get("senha"), request.form.get("confirmacao"))
        if erro:
            flash(erro, "erro")
        else:
            executar("UPDATE usuarios SET senha = %s, trocar_senha = FALSE WHERE LOWER(email) = %s;",
                     (gerar_hash_senha(request.form["senha"].strip()), registro["email"]))
            executar("UPDATE recuperacoes_senha SET usado = TRUE WHERE token = %s;", (token,))
            db().commit()
            flash("Senha redefinida! Você já pode entrar com a nova senha.", "sucesso")
            return redirect(url_for("login"))
    return render_template("redefinir_senha.html", problema=None, email=registro["email"], token=token)


@app.route("/trocar-senha", methods=["GET", "POST"])
@login_obrigatorio()
def trocar_senha():
    usuario = usuario_atual()
    if not usuario["trocar_senha"]:
        return redirect(url_for("inicio"))
    if request.method == "POST":
        erro = problema_nova_senha_ngi(request.form.get("senha"), request.form.get("confirmacao"))
        if erro:
            flash(erro, "erro")
        else:
            executar("UPDATE usuarios SET senha = %s, trocar_senha = FALSE WHERE LOWER(email) = %s;",
                     (gerar_hash_senha(request.form["senha"].strip()), usuario["email"].lower()))
            db().commit()
            flash("Senha alterada!", "sucesso")
            return redirect(url_for("inicio"))
    return render_template("trocar_senha.html")


# =============================================================================
# TELA: PAINEL GERAL (administrador)
# =============================================================================
@app.route("/painel")
@login_obrigatorio(somente_admin=True)
def painel():
    produtos = consultar("""
        SELECT codigo, item, COALESCE(quantidade, 0) AS quantidade, categoria,
               COALESCE(valor_unitario, 0) AS valor_unitario
        FROM produtos ORDER BY codigo ASC;
    """)
    for produto in produtos:
        produto["valor_total"] = float(produto["quantidade"]) * float(produto["valor_unitario"])
    categorias = [linha["nome"] for linha in consultar("SELECT nome FROM categorias ORDER BY nome;")]
    total_movimentacoes = consultar_um("SELECT COUNT(*) AS total FROM movimentacoes;")["total"]
    indicadores = {
        "itens": len(produtos),
        "esgotados": sum(1 for p in produtos if int(p["quantidade"]) == 0),
        "movimentacoes": total_movimentacoes,
    }
    return render_template("painel.html", produtos=produtos, categorias=categorias, indicadores=indicadores,
                           filtro=request.args.get("filtro", ""), titulo="Painel Geral")


# =============================================================================
# UTILITÁRIOS DAS TELAS
# =============================================================================
def hoje():
    """Data de hoje no horário de Brasília (o servidor fica em UTC)."""
    return datetime.now(ZoneInfo("America/Sao_Paulo")).date()


def ler_data(valor, padrao=None):
    try:
        return date.fromisoformat(str(valor).strip()) if valor else padrao
    except ValueError:
        return padrao


def ler_int(valor, padrao=0):
    try:
        return int(str(valor).strip())
    except (TypeError, ValueError):
        return padrao


def ler_valor(valor):
    """Valor em reais digitado com vírgula ou ponto (ex.: 12,50). None se inválido."""
    texto = str(valor or "0").strip().replace("R$", "").replace(" ", "")
    if "," in texto:
        texto = texto.replace(".", "").replace(",", ".")
    try:
        numero = round(float(texto), 2)
    except ValueError:
        return None
    return numero if numero >= 0 else None


def texto_qtd_itens(quantidade):
    return f"{quantidade} {'item' if quantidade == 1 else 'itens'}"


def texto_periodo(inicio, fim):
    if inicio == fim:
        return inicio.strftime("%d/%m/%Y")
    return f"{inicio.strftime('%d/%m/%Y')} a {fim.strftime('%d/%m/%Y')}"


def col(campo, rotulo, tipo="texto", classe=""):
    """Coluna de tabela. tipo: texto, num, moeda, data, status, codigo."""
    return {"campo": campo, "rotulo": rotulo, "tipo": tipo, "classe": classe}


def com_busca(linhas, *campos):
    """Prepara o texto que a busca da tabela procura (no navegador)."""
    for linha in linhas:
        linha["_busca"] = " ".join(str(linha.get(c) or "") for c in campos).lower()
    return linhas


def lista_coordenacoes():
    siglas = [linha["sigla"] for linha in consultar("SELECT sigla FROM coordenacoes ORDER BY sigla;")]
    return siglas or ["GERAL"]


def guardar_retorno():
    """Guarda o que foi digitado para a tela voltar preenchida depois de um erro."""
    session["_retorno"] = {k: v for k, v in request.form.items() if k not in ("_csrf", "senha", "confirmacao")}


@app.template_global("retorno")
def retorno(campo, padrao=""):
    return g.get("retorno", {}).get(campo, padrao)


def recarregar(**parametros):
    """Depois de gravar, volta para a mesma tela (evita reenviar ao apertar F5)."""
    destino = dict(request.view_args or {})
    destino.update({k: v for k, v in parametros.items() if v not in (None, "")})
    return redirect(url_for(request.endpoint, **destino))


def falha(mensagem, **parametros):
    db().rollback()
    flash(mensagem, "erro")
    guardar_retorno()
    return recarregar(**parametros)


def ler_carrinho():
    """Itens do carrinho enviados pela tela: [(chave, quantidade), ...]."""
    try:
        brutos = json.loads(request.form.get("itens") or "[]")
    except ValueError:
        return []
    somados = {}
    for item in brutos if isinstance(brutos, list) else []:
        if not isinstance(item, dict):
            continue
        chave, quantidade = str(item.get("chave", "")).strip(), ler_int(item.get("quantidade"))
        if chave and quantidade > 0:
            somados[chave] = somados.get(chave, 0) + quantidade
    return list(somados.items())


def enviar_email_em_segundo_plano(destinatario, assunto, corpo_html):
    """A tela não espera o e-mail sair."""
    threading.Thread(target=enviar_email_notificacao, args=(destinatario, assunto, corpo_html), daemon=True).start()


def processar_foto(arquivo):
    """Valida e reduz a foto enviada (até 5 MB, PNG ou JPEG). None se não veio foto."""
    if arquivo is None or not arquivo.filename:
        return None
    dados = arquivo.read()
    if not dados:
        return None
    if len(dados) > 5 * 1024 * 1024:
        raise ValueError("A foto deve ter até 5 MB.")
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(dados)) as original:
            imagem = ImageOps.exif_transpose(original)
            if imagem.mode in ("RGBA", "LA", "P"):
                imagem = imagem.convert("RGBA")
                fundo = Image.new("RGB", imagem.size, (255, 255, 255))
                fundo.paste(imagem, mask=imagem.split()[-1])
                imagem = fundo
            else:
                imagem = imagem.convert("RGB")
            imagem.thumbnail((1000, 1000))
            destino = io.BytesIO()
            imagem.save(destino, format="JPEG", quality=85)
            return destino.getvalue()
    except Exception:
        raise ValueError("Selecione uma imagem PNG ou JPEG válida, com até 5 MB.")


def miniatura(foto):
    """Versão pequena da foto para os cartões (a original continua no banco)."""
    from PIL import Image, ImageOps
    try:
        with Image.open(io.BytesIO(foto)) as original:
            imagem = ImageOps.exif_transpose(original).convert("RGB")
            imagem.thumbnail((420, 420))
            destino = io.BytesIO()
            imagem.save(destino, format="JPEG", quality=82, optimize=True)
            return destino.getvalue()
    except Exception:
        return foto


@app.route("/foto/<tipo>/<path:chave>")
@login_obrigatorio()
def foto(tipo, chave):
    """Foto dos catálogos. O navegador guarda; o ?v= muda quando a foto muda."""
    destino = {"emprestimo": ("emprestimo_itens", "id"), "livro": ("produtos_livros", "codigo")}.get(tipo)
    if not destino:
        abort(404)
    tabela, coluna = destino
    valor = ler_int(chave, None) if coluna == "id" else chave
    if valor is None:
        abort(404)
    linha = consultar_um(f"SELECT foto FROM {tabela} WHERE {coluna} = %s;", (valor,))
    if not linha or linha["foto"] is None:
        abort(404)
    resposta = Response(miniatura(bytes(linha["foto"])), mimetype="image/jpeg")
    resposta.headers["Cache-Control"] = "private, max-age=86400"
    return resposta


def url_foto(tipo, chave, versao):
    return url_for("foto", tipo=tipo, chave=chave, v=versao) if versao else None


# =============================================================================
# ESTOQUES (geral, Brigada, Pesquisa e Livros funcionam do mesmo jeito)
# =============================================================================
ESTOQUES = {
    "GERAL": {"produtos": "produtos", "mov": "movimentacoes", "categorias": "categorias", "nome": "item", "rotulo": "Almoxarifado geral"},
    "BRIGADA": {"produtos": "produtos_brigada", "mov": "movimentacoes_brigada", "categorias": "categorias_brigada", "nome": "item", "rotulo": "Brigada"},
    "PESQUISA": {"produtos": "produtos_pesquisa", "mov": "movimentacoes_pesquisa", "categorias": "categorias_pesquisa", "nome": "item", "rotulo": "Pesquisa"},
    "LIVROS": {"produtos": "produtos_livros", "mov": "movimentacoes_livros", "categorias": None, "nome": "titulo", "rotulo": "Livros e Produtos"},
}


def estoque(origem):
    return ESTOQUES.get(origem or "GERAL", ESTOQUES["GERAL"])


def registrar_entrada(origem, codigo, quantidade, data_mov, responsavel, coordenacao, tipo="Entrada"):
    """Soma ao saldo e registra no histórico. Devolve (nome, novo saldo)."""
    e = estoque(origem)
    linha = consultar_um(
        f"UPDATE {e['produtos']} SET quantidade = COALESCE(quantidade, 0) + %s WHERE codigo = %s "
        f"RETURNING {e['nome']} AS nome, quantidade;", (quantidade, codigo))
    if not linha:
        raise ValueError("Material não encontrado. Atualize a página.")
    executar(f"INSERT INTO {e['mov']} (data, tipo, codigo, {e['nome']}, quantidade, responsavel, coordenacao) "
             f"VALUES (%s, %s, %s, %s, %s, %s, %s);",
             (data_mov.isoformat(), tipo, codigo, linha["nome"], quantidade, responsavel, coordenacao))
    return linha["nome"], int(linha["quantidade"])


def registrar_saida(origem, codigo, quantidade, data_mov, responsavel, coordenacao):
    """Baixa do saldo (só se houver saldo) e registra no histórico."""
    e = estoque(origem)
    linha = consultar_um(
        f"UPDATE {e['produtos']} SET quantidade = quantidade - %s WHERE codigo = %s AND quantidade >= %s "
        f"RETURNING {e['nome']} AS nome, quantidade;", (quantidade, codigo, quantidade))
    if not linha:
        atual = consultar_um(f"SELECT COALESCE(quantidade, 0) AS quantidade FROM {e['produtos']} WHERE codigo = %s;", (codigo,))
        if not atual:
            raise ValueError("Material não encontrado. Atualize a página.")
        raise ValueError(f"Saldo insuficiente! O material possui apenas {atual['quantidade']} unidades no estoque.")
    executar(f"INSERT INTO {e['mov']} (data, tipo, codigo, {e['nome']}, quantidade, responsavel, coordenacao) "
             f"VALUES (%s, 'Saída', %s, %s, %s, %s, %s);",
             (data_mov.isoformat(), codigo, linha["nome"], quantidade, responsavel, coordenacao))
    return linha["nome"], int(linha["quantidade"])


def conferir_carrinho_estoque(origem, itens):
    """Confere o carrinho com o saldo atual. Devolve (válidos, problemas)."""
    e = estoque(origem)
    saldos = {linha["codigo"]: linha for linha in consultar(
        f"SELECT codigo, {e['nome']} AS nome, COALESCE(quantidade, 0) AS quantidade FROM {e['produtos']} WHERE codigo = ANY(%s);",
        ([codigo for codigo, _ in itens],))}
    validos, problemas = [], []
    for codigo, quantidade in itens:
        linha = saldos.get(codigo)
        if not linha:
            problemas.append(f"o item {codigo} não existe mais")
        elif quantidade > int(linha["quantidade"]):
            problemas.append(f'"{linha["nome"]}": pedido {quantidade}, saldo {linha["quantidade"]}')
        else:
            validos.append((codigo, linha["nome"], quantidade))
    return validos, problemas


def inserir_pedidos_material(validos, coordenacao, observacao, origem):
    """Todos os itens do carrinho seguem juntos (mesmo lote) para aprovação."""
    usuario, lote = usuario_atual(), str(uuid.uuid4())
    for codigo, nome, quantidade in validos:
        executar("""
            INSERT INTO solicitacoes_almoxarifado
            (tipo, referencia_codigo, item_nome, quantidade, solicitante_nome, solicitante_email, coordenacao,
             status, observacao, lote_id, origem_estoque)
            VALUES ('MATERIAL', %s, %s, %s, %s, %s, %s, 'PENDENTE', %s, %s, %s);
        """, (codigo, nome, quantidade, usuario["nome"], usuario["email"], coordenacao, observacao, lote, origem))
    db().commit()


def historico_movimentacoes(origem):
    e = estoque(origem)
    linhas = consultar(f"""
        SELECT id, data, tipo, codigo, {e['nome']} AS item, quantidade, responsavel, coordenacao
        FROM {e['mov']} ORDER BY id DESC;""")
    for linha in linhas:
        linha["data"] = ler_data(linha["data"], linha["data"])
    return com_busca(linhas, "codigo", "item", "responsavel", "coordenacao", "tipo")


COLUNAS_HISTORICO = [col("data", "Data", "data"), col("tipo", "Tipo", "status"), col("codigo", "Código", "codigo"),
                     col("item", "Item"), col("quantidade", "Quantidade", "num"), col("responsavel", "Responsável"),
                     col("coordenacao", "Coordenação")]


# =============================================================================
# TELA: MATERIAIS DISPONÍVEIS (consulta e pedido do almoxarifado geral)
# =============================================================================
@app.route("/materiais", methods=["GET", "POST"])
@login_obrigatorio()
def materiais():
    if request.method == "POST":
        itens = ler_carrinho()
        if not itens:
            return falha("Adicione ao menos um material ao carrinho.")
        coordenacao = request.form.get("coordenacao", "").strip()
        if not coordenacao:
            return falha("Escolha a coordenação.")
        validos, problemas = conferir_carrinho_estoque("GERAL", itens)
        if problemas:
            return falha("Não foi possível enviar: " + "; ".join(problemas) + ". Ajuste o carrinho.")
        inserir_pedidos_material(validos, coordenacao, request.form.get("observacao", "").strip(), "GERAL")
        flash("Sua solicitação foi encaminhada com sucesso!", "sucesso")
        return recarregar()
    produtos = com_busca(consultar(
        "SELECT codigo, item, quantidade, categoria FROM produtos WHERE quantidade > 0 ORDER BY codigo;"), "codigo", "item")
    for produto in produtos:
        produto["_dados"] = {"categoria": produto["categoria"] or ""}
    return render_template("materiais.html", titulo="Materiais Disponíveis", produtos=produtos,
                           categorias=sorted({p["categoria"] for p in produtos if p["categoria"]}),
                           coordenacoes=lista_coordenacoes())


# =============================================================================
# TELAS: MATERIAIS BRIGADA E MATERIAIS PESQUISA (estoques setoriais)
# =============================================================================
# Os dois funcionam igual; o que muda fica nesta configuração.
SETORES = {
    "brigada": {
        "titulo": "Materiais Brigada", "subtitulo": "Estoque próprio da Brigada, separado do almoxarifado geral",
        "nome_estoque": "estoque da Brigada", "coordenacao": "BRIGADA", "coordenacao_pedido": "Brigada",
        "origem": "BRIGADA", "rotulo_mov": "Brigada", "titulo_pedido": "Nova solicitação de material da Brigada",
        "exemplo_categorias": "Ex: EPI, Combate a Incêndio, Primeiros Socorros",
        "exemplo_observacao": "Ex.: material para a operação de sábado",
    },
    "pesquisa": {
        "titulo": "Materiais Pesquisa", "subtitulo": "Estoque próprio de materiais de pesquisa (COLMOP), separado do almoxarifado geral",
        "nome_estoque": "estoque de Pesquisa", "coordenacao": "COLMOP", "coordenacao_pedido": "COLMOP",
        "origem": "PESQUISA", "rotulo_mov": "Pesquisa", "titulo_pedido": "Nova solicitação de material de pesquisa",
        "exemplo_categorias": "Ex: Coleta, Campo, Laboratório, Monitoramento",
        "exemplo_observacao": "Ex.: material para a campanha de campo da próxima semana",
    },
}
ABAS_SETOR = [("itens", "Itens disponíveis", "inventory_2"), ("solicitar", "Fazer solicitação", "cart"),
              ("cadastrar", "Cadastrar item", "plus"), ("categorias", "Categorias", "tag"),
              ("entrada", "Registro de entrada", "entrada"), ("saida", "Registro de saída", "saida"),
              ("historico", "Histórico", "history"), ("editar", "Editar / excluir", "edit")]


def acoes_cadastro_produto(origem, acao, aba, rotulo_estoque, rotulo_mov):
    """Cadastrar, entrada, saída, editar e excluir (Brigada, Pesquisa e Cadastro de Produtos)."""
    e = estoque(origem)
    usuario = usuario_atual()
    form = request.form
    if acao == "cadastrar":
        codigo, nome = form.get("codigo", "").strip(), form.get("nome", "").strip()
        if not codigo or not nome:
            return falha("Preencha ao menos o Código e o Nome do Material!", aba=aba)
        valor = ler_valor(form.get("valor"))
        if valor is None:
            return falha("Valor unitário inválido.", aba=aba)
        try:
            executar(f"INSERT INTO {e['produtos']} (codigo, item, quantidade, categoria, valor_unitario) VALUES (%s, %s, %s, %s, %s);",
                     (codigo, nome, max(0, ler_int(form.get("quantidade"))), form.get("categoria") or None, valor))
            db().commit()
        except psycopg2.IntegrityError:
            return falha(f"Erro! Código {codigo} já existe.", aba=aba)
        flash(f"Sucesso! {nome} adicionado ao {rotulo_estoque}.", "sucesso")
        return recarregar(aba=aba)
    if acao in ("entrada", "saida"):
        codigo, quantidade = form.get("codigo", ""), ler_int(form.get("quantidade"))
        data_mov = ler_data(form.get("data"), hoje())
        if quantidade < 1:
            return falha("Informe uma quantidade maior que zero.", aba=aba)
        try:
            if acao == "entrada":
                nome, saldo = registrar_entrada(origem, codigo, quantidade, data_mov, usuario["nome"], rotulo_mov)
                texto = "Entrada"
            else:
                responsavel = form.get("responsavel", "").strip()
                if not responsavel:
                    return falha("Por favor, digite o nome da pessoa responsável pela retirada.", aba=aba)
                nome, saldo = registrar_saida(origem, codigo, quantidade, data_mov, responsavel, form.get("coordenacao", ""))
                texto = "Saída"
            db().commit()
        except ValueError as erro:
            return falha(str(erro), aba=aba)
        flash(f"{texto} de {quantidade} un. de '{nome}' registrada! Novo saldo: {saldo}.", "sucesso")
        return recarregar(aba=aba)
    if acao == "editar":
        original, codigo, nome = form.get("codigo_original", ""), form.get("codigo", "").strip(), form.get("nome", "").strip()
        valor = ler_valor(form.get("valor"))
        if not codigo or not nome or valor is None:
            return falha("Preencha o código, o nome e um valor unitário válido.", aba=aba, codigo=original)
        try:
            alterados = executar(f"""UPDATE {e['produtos']} SET codigo = %s, item = %s, quantidade = %s, categoria = %s, valor_unitario = %s
                                     WHERE codigo = %s;""",
                                 (codigo, nome, max(0, ler_int(form.get("quantidade"))), form.get("categoria") or None, valor, original))
            db().commit()
        except psycopg2.IntegrityError:
            return falha("Já existe outro item com esse código.", aba=aba, codigo=original)
        if not alterados:
            return falha("Item não encontrado. Atualize a página.", aba=aba)
        flash("Modificado com sucesso!", "sucesso")
        return recarregar(aba=aba, codigo=codigo)
    if acao == "excluir":
        executar(f"DELETE FROM {e['produtos']} WHERE codigo = %s;", (form.get("codigo_original", ""),))
        db().commit()
        flash("Removido com sucesso.", "aviso")
        return recarregar(aba=aba)
    return None


def tela_setor(chave):
    cfg = SETORES[chave]
    e = estoque(cfg["origem"])
    usuario = usuario_atual()
    if not usuario["admin"] and usuario["coordenacao_normalizada"] != cfg["coordenacao"]:
        flash(f"Acesso restrito à coordenação {cfg['coordenacao']}.", "erro")
        return redirect(url_for("inicio"))
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        if acao == "solicitar":
            itens = ler_carrinho()
            if not itens:
                return falha("Adicione ao menos um material ao carrinho.", aba=aba)
            validos, problemas = conferir_carrinho_estoque(cfg["origem"], itens)
            if problemas:
                return falha("Não foi possível enviar: " + "; ".join(problemas) + ". Ajuste o carrinho.", aba=aba)
            inserir_pedidos_material(validos, cfg["coordenacao_pedido"], request.form.get("observacao", "").strip(), cfg["origem"])
            flash("Sua solicitação foi encaminhada com sucesso!", "sucesso")
            return recarregar(aba=aba)
        if not usuario["admin"]:
            flash("Essa ação é só para administradores.", "erro")
            return recarregar()
        if acao == "categoria_adicionar":
            nome = request.form.get("nome", "").strip()
            if not nome:
                return falha("Digite o nome da categoria.", aba=aba)
            try:
                executar(f"INSERT INTO {e['categorias']} (nome) VALUES (%s);", (nome,))
                db().commit()
            except psycopg2.IntegrityError:
                return falha("Esta categoria já existe.", aba=aba)
            flash("Categoria adicionada!", "sucesso")
            return recarregar(aba=aba)
        if acao == "categoria_excluir":
            executar(f"DELETE FROM {e['categorias']} WHERE nome = %s;", (request.form.get("nome", ""),))
            db().commit()
            flash("Categoria excluída.", "aviso")
            return recarregar(aba=aba)
        resposta = acoes_cadastro_produto(cfg["origem"], acao, aba, cfg["nome_estoque"], cfg["rotulo_mov"])
        return resposta or recarregar(aba=aba)

    aba = request.args.get("aba", "itens") if usuario["admin"] else "solicitar"
    if aba not in [a[0] for a in ABAS_SETOR]:
        aba = "itens"
    produtos = com_busca(consultar(
        f"SELECT codigo, item, COALESCE(quantidade, 0) AS quantidade, categoria, COALESCE(valor_unitario, 0) AS valor_unitario "
        f"FROM {e['produtos']} ORDER BY codigo;"), "codigo", "item")
    categorias = [linha["nome"] for linha in consultar(f"SELECT nome FROM {e['categorias']} ORDER BY nome;")]
    dados = {"produtos": produtos, "disponiveis": [p for p in produtos if int(p["quantidade"]) > 0], "categorias": categorias}
    if aba == "historico":
        dados["historico"] = historico_movimentacoes(cfg["origem"])
    if aba == "editar" and produtos:
        codigo = request.args.get("codigo")
        dados["selecionado"] = next((p for p in produtos if p["codigo"] == codigo), produtos[0])
    return render_template("setor.html", titulo=cfg["titulo"], cfg=cfg, chave=chave, aba=aba, abas=ABAS_SETOR,
                           coordenacoes=lista_coordenacoes(), colunas_historico=COLUNAS_HISTORICO, **dados)


@app.route("/brigada", methods=["GET", "POST"])
@login_obrigatorio()
def brigada():
    return tela_setor("brigada")


@app.route("/pesquisa", methods=["GET", "POST"])
@login_obrigatorio()
def pesquisa():
    return tela_setor("pesquisa")


# =============================================================================
# TELA: LIVROS E PRODUTOS (catálogo com foto)
# =============================================================================
ABAS_LIVROS = [("itens", "Itens disponíveis", "menu_book"), ("solicitar", "Fazer solicitação", "cart"),
               ("cadastrar", "Cadastrar item", "plus"), ("entrada", "Registro de entrada", "entrada"),
               ("saida", "Registro de saída", "saida"), ("historico", "Histórico", "history"),
               ("editar", "Editar / excluir", "edit")]


@app.route("/livros", methods=["GET", "POST"])
@login_obrigatorio()
def livros():
    usuario = usuario_atual()
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        form = request.form
        if acao == "solicitar":
            itens = ler_carrinho()
            coordenacao, justificativa = form.get("coordenacao", "").strip(), form.get("justificativa", "").strip()
            if not itens:
                return falha("Adicione ao menos um item ao carrinho.", aba=aba)
            if not justificativa:
                return falha("A Justificativa é obrigatória para solicitar livros/livretos!", aba=aba)
            validos, problemas = conferir_carrinho_estoque("LIVROS", itens)
            if problemas:
                return falha("Não foi possível enviar: " + "; ".join(problemas) + ". Ajuste o carrinho.", aba=aba)
            inserir_pedidos_material(validos, coordenacao, justificativa, "LIVROS")
            flash("Sua solicitação foi encaminhada com sucesso!", "sucesso")
            return recarregar(aba=aba)
        if not usuario["admin"]:
            flash("Essa ação é só para administradores.", "erro")
            return recarregar()
        try:
            if acao == "cadastrar":
                codigo, titulo_livro = form.get("codigo", "").strip(), form.get("titulo", "").strip()
                if not codigo or not titulo_livro:
                    return falha("Preencha ao menos o Código e o Título!", aba=aba)
                foto_livro = processar_foto(request.files.get("foto"))
                if foto_livro is None:
                    return falha("A foto de referência é obrigatória para cadastrar um item.", aba=aba)
                executar("INSERT INTO produtos_livros (codigo, titulo, tipo, quantidade, foto) VALUES (%s, %s, %s, %s, %s);",
                         (codigo, titulo_livro, form.get("tipo", "Livro"), max(0, ler_int(form.get("quantidade"))), psycopg2.Binary(foto_livro)))
                db().commit()
                flash(f"Sucesso! '{titulo_livro}' adicionado ao catálogo.", "sucesso")
            elif acao in ("entrada", "saida"):
                codigo, quantidade, data_mov = form.get("codigo", ""), ler_int(form.get("quantidade")), ler_data(form.get("data"), hoje())
                if quantidade < 1:
                    return falha("Informe uma quantidade maior que zero.", aba=aba)
                if acao == "entrada":
                    nome, saldo = registrar_entrada("LIVROS", codigo, quantidade, data_mov, usuario["nome"], "-")
                    flash(f"Entrada de {quantidade} un. de '{nome}' registrada! Novo saldo: {saldo}.", "sucesso")
                else:
                    responsavel = form.get("responsavel", "").strip()
                    if not responsavel:
                        return falha("Por favor, digite o nome da pessoa responsável pela retirada.", aba=aba)
                    nome, saldo = registrar_saida("LIVROS", codigo, quantidade, data_mov, responsavel, form.get("coordenacao", ""))
                    flash(f"Saída de {quantidade} un. de '{nome}' registrada! Novo saldo: {saldo}.", "sucesso")
                db().commit()
            elif acao == "editar":
                original, codigo, titulo_livro = form.get("codigo_original", ""), form.get("codigo", "").strip(), form.get("titulo", "").strip()
                if not codigo or not titulo_livro:
                    return falha("Preencha o código e o título.", aba=aba, codigo=original)
                nova_foto = processar_foto(request.files.get("foto"))
                executar("UPDATE produtos_livros SET codigo = %s, titulo = %s, tipo = %s, quantidade = %s WHERE codigo = %s;",
                         (codigo, titulo_livro, form.get("tipo", "Livro"), max(0, ler_int(form.get("quantidade"))), original))
                if nova_foto is not None:
                    executar("UPDATE produtos_livros SET foto = %s WHERE codigo = %s;", (psycopg2.Binary(nova_foto), codigo))
                elif form.get("remover_foto"):
                    executar("UPDATE produtos_livros SET foto = NULL WHERE codigo = %s;", (codigo,))
                db().commit()
                flash("Modificado com sucesso!", "sucesso")
                return recarregar(aba=aba, codigo=codigo)
            elif acao == "excluir":
                executar("DELETE FROM produtos_livros WHERE codigo = %s;", (form.get("codigo_original", ""),))
                db().commit()
                flash("Removido com sucesso.", "aviso")
        except psycopg2.IntegrityError:
            return falha("Já existe um item com esse código.", aba=aba)
        except ValueError as erro:
            return falha(str(erro), aba=aba)
        return recarregar(aba=aba)

    abas = ABAS_LIVROS if usuario["admin"] else [("itens", "Itens disponíveis", "menu_book"), ("solicitar", "Fazer solicitação (carrinho)", "cart")]
    aba = request.args.get("aba", "itens")
    if aba not in [a[0] for a in abas]:
        aba = "itens"
    todos = com_busca(consultar(
        "SELECT codigo, titulo, tipo, COALESCE(quantidade, 0) AS quantidade, pg_column_size(foto) AS foto_versao "
        "FROM produtos_livros ORDER BY titulo;"), "codigo", "titulo", "tipo")
    for livro in todos:
        livro["foto_url"] = url_foto("livro", livro["codigo"], livro["foto_versao"])
    disponiveis = [l for l in todos if int(l["quantidade"]) > 0]
    indicadores = {"titulos": len(todos), "exemplares": sum(max(0, int(l["quantidade"])) for l in todos),
                   "sem_estoque": sum(1 for l in todos if int(l["quantidade"]) <= 0)}
    dados = {}
    if aba == "historico":
        dados["historico"] = historico_movimentacoes("LIVROS")
    if aba == "editar" and todos:
        codigo = request.args.get("codigo")
        dados["selecionado"] = next((l for l in todos if l["codigo"] == codigo), todos[0])
    return render_template("livros.html", titulo="Livros e Produtos", aba=aba, abas=abas,
                           catalogo=todos if usuario["admin"] else disponiveis, todos=todos, disponiveis=disponiveis,
                           indicadores=indicadores, coordenacoes=lista_coordenacoes(),
                           colunas_historico=COLUNAS_HISTORICO, **dados)


# =============================================================================
# TELA: MOVIMENTAÇÃO DE ESTOQUE (almoxarifado geral)
# =============================================================================
ABAS_MOVIMENTACAO = [("entrada", "Registro de entrada", "entrada"), ("saida", "Registro de saída", "saida"),
                     ("devolucao", "Registro de devolução", "devolucao"), ("historico", "Histórico", "history")]


@app.route("/movimentacao", methods=["GET", "POST"])
@login_obrigatorio(somente_admin=True)
def movimentacao():
    usuario = usuario_atual()
    if request.method == "POST":
        acao, aba, form = request.form.get("acao"), request.form.get("aba") or None, request.form
        quantidade, data_mov = ler_int(form.get("quantidade")), ler_data(form.get("data"), hoje())
        if quantidade < 1:
            return falha("Informe uma quantidade maior que zero.", aba=aba)
        try:
            if acao == "entrada":
                nome, saldo = registrar_entrada("GERAL", form.get("codigo", ""), quantidade, data_mov, usuario["nome"], "Almoxarifado")
                flash(f"Entrada de {quantidade} un. de '{nome}' registrada! Novo saldo: {saldo}.", "sucesso")
            elif acao == "saida":
                responsavel = form.get("responsavel", "").strip()
                if not responsavel:
                    return falha("Por favor, digite o nome da pessoa responsável pela retirada.", aba=aba)
                nome, saldo = registrar_saida("GERAL", form.get("codigo", ""), quantidade, data_mov, responsavel, form.get("coordenacao", ""))
                flash(f"Saída de {quantidade} un. de '{nome}' registrada! Novo saldo: {saldo}.", "sucesso")
            elif acao == "devolucao_vinculada":
                quem = form.get("quem", "").strip()
                if not quem:
                    return falha("Informe quem está devolvendo.", aba=aba)
                # Trava a solicitação: duas pessoas não registram a mesma sobra ao mesmo tempo.
                sol = consultar_um("""
                    SELECT id, referencia_codigo, item_nome, coordenacao, quantidade - COALESCE(quantidade_devolvida, 0) AS restante,
                           COALESCE(origem_estoque, 'GERAL') AS origem
                    FROM solicitacoes_almoxarifado WHERE id = %s AND tipo = 'MATERIAL' AND status = 'APROVADA' FOR UPDATE;
                """, (ler_int(form.get("solicitacao")),))
                if not sol or int(sol["restante"]) < quantidade:
                    return falha("A quantidade informada é maior que o saldo ainda não devolvido desta solicitação.", aba=aba)
                try:
                    registrar_entrada(sol["origem"], sol["referencia_codigo"], quantidade, data_mov, quem, sol["coordenacao"], tipo="Devolução")
                except ValueError:
                    return falha("O produto desta solicitação não existe mais no cadastro. Cadastre-o novamente e registre uma entrada.", aba=aba)
                executar("UPDATE solicitacoes_almoxarifado SET quantidade_devolvida = COALESCE(quantidade_devolvida, 0) + %s WHERE id = %s;",
                         (quantidade, sol["id"]))
                flash(f"Devolução de {quantidade} un. de '{sol['item_nome']}' registrada (solicitação nº {sol['id']}). O saldo voltou ao estoque.", "sucesso")
            elif acao == "devolucao_avulsa":
                quem = form.get("quem", "").strip()
                if not quem:
                    return falha("Informe quem está devolvendo.", aba=aba, modo="avulsa")
                nome, _ = registrar_entrada("GERAL", form.get("codigo", ""), quantidade, data_mov, quem, form.get("coordenacao", ""), tipo="Devolução")
                flash(f"Devolução de {quantidade} un. de '{nome}' registrada. O saldo voltou ao estoque.", "sucesso")
                db().commit()
                return recarregar(aba=aba, modo="avulsa")
            db().commit()
        except ValueError as erro:
            return falha(str(erro), aba=aba)
        return recarregar(aba=aba)

    aba = request.args.get("aba", "entrada")
    if aba not in [a[0] for a in ABAS_MOVIMENTACAO]:
        aba = "entrada"
    dados = {"produtos": consultar("SELECT codigo, item, COALESCE(quantidade, 0) AS quantidade FROM produtos ORDER BY codigo;")}
    if aba == "historico":
        dados["historico"] = historico_movimentacoes("GERAL")
    if aba == "devolucao":
        aprovadas = consultar("""
            SELECT id, item_nome, quantidade, COALESCE(quantidade_devolvida, 0) AS devolvida, solicitante_nome,
                   coordenacao, data_decisao, COALESCE(origem_estoque, 'GERAL') AS origem
            FROM solicitacoes_almoxarifado
            WHERE tipo = 'MATERIAL' AND status = 'APROVADA' AND quantidade > COALESCE(quantidade_devolvida, 0)
            ORDER BY data_decisao DESC NULLS LAST, id DESC;""")
        for sol in aprovadas:
            sol["quando"] = converter_para_horario_br(sol["data_decisao"]).strftime("%d/%m/%Y") if sol["data_decisao"] else "-"
            sol["origem_rotulo"] = estoque(sol["origem"])["rotulo"]
            sol["restante"] = int(sol["quantidade"]) - int(sol["devolvida"])
        dados["aprovadas"] = aprovadas
    return render_template("movimentacao.html", titulo="Movimentação de Estoque", aba=aba, abas=ABAS_MOVIMENTACAO,
                           coordenacoes=lista_coordenacoes(), colunas_historico=COLUNAS_HISTORICO,
                           modo=request.args.get("modo", "vinculada"), hoje=hoje(), **dados)


# =============================================================================
# EMPRÉSTIMOS POR DATA (RESERVA) - mesma regra do SIGAL em Streamlit
# =============================================================================
# Um empréstimo aprovado ocupa o item só no seu período (retirada até a
# devolução prevista). Item emprestado até o dia 13 fica livre a partir do 14.
SQL_DISPONIVEL_HOJE = """
    GREATEST(0, ei.quantidade_total - COALESCE((
        SELECT SUM(r.quantidade) FROM emprestimo_registros r
        WHERE r.item_id = ei.id AND r.status = 'EMPRESTADO' AND r.data_retirada <= %(hoje)s
    ), 0))
"""


def atualizar_disponivel_emprestimos():
    """Recalcula o "disponível hoje" de todos os itens (não confirma a gravação)."""
    return executar(f"UPDATE emprestimo_itens ei SET quantidade_disponivel = {SQL_DISPONIVEL_HOJE} "
                    f"WHERE ei.quantidade_disponivel IS DISTINCT FROM {SQL_DISPONIVEL_HOJE};", {"hoje": hoje()})


def sincronizar_disponivel_emprestimos():
    """Ao abrir as telas: no dia da retirada de uma reserva, o item deixa de estar livre hoje."""
    try:
        if atualizar_disponivel_emprestimos():
            db().commit()
        else:
            db().rollback()
    except Exception as erro:
        db().rollback()
        print(f"[EMPRESTIMOS] Não foi possível recalcular a disponibilidade: {erro}")


def ocupacao_emprestimos(inicio, fim):
    """Maior quantidade de cada item ocupada ao mesmo tempo entre as datas.
    Empréstimo atrasado continua ocupando o item até hoje (ainda não voltou)."""
    dia_hoje = hoje()
    registros = consultar("""
        SELECT item_id, quantidade, data_retirada, data_prevista FROM emprestimo_registros
        WHERE status = 'EMPRESTADO' AND data_retirada <= %s AND GREATEST(data_prevista, %s) >= %s;
    """, (fim, dia_hoje, inicio))
    eventos_por_item = {}
    for r in registros:
        comeco, termino = max(r["data_retirada"], inicio), min(max(r["data_prevista"], dia_hoje), fim)
        eventos = eventos_por_item.setdefault(r["item_id"], [])
        eventos.append((comeco, int(r["quantidade"])))
        eventos.append((termino + timedelta(days=1), -int(r["quantidade"])))
    ocupacao = {}
    for item_id, eventos in eventos_por_item.items():
        atual = pico = 0
        for _, variacao in sorted(eventos):   # no mesmo dia, a saída (negativa) vem antes
            atual += variacao
            pico = max(pico, atual)
        ocupacao[item_id] = pico
    return ocupacao


def livres_no_periodo(inicio, fim):
    """{id do item: unidades livres no período}."""
    ocupacao = ocupacao_emprestimos(inicio, fim)
    return {l["id"]: max(0, int(l["quantidade_total"]) - ocupacao.get(l["id"], 0))
            for l in consultar("SELECT id, quantidade_total FROM emprestimo_itens;")}


@app.route("/api/emprestimos/livres")
@login_obrigatorio()
def api_emprestimos_livres():
    """Usado pela tela: ao trocar as datas, a lista mostra o que está livre."""
    inicio, fim = ler_data(request.args.get("inicio")), ler_data(request.args.get("fim"))
    if not inicio or not fim or fim < inicio:
        return {"erro": "Período inválido."}, 400
    return {str(k): v for k, v in livres_no_periodo(inicio, fim).items()}


def itens_emprestimo():
    itens = consultar("""
        SELECT ei.id, ei.codigo, ei.item, ei.quantidade_total, ei.quantidade_disponivel, ei.observacao,
               pg_column_size(ei.foto) AS foto_versao,
               (SELECT MIN(er.data_prevista) FROM emprestimo_registros er
                WHERE er.item_id = ei.id AND er.status = 'EMPRESTADO' AND er.data_retirada <= %s) AS previsao
        FROM emprestimo_itens ei ORDER BY ei.codigo ASC NULLS LAST, ei.item;
    """, (hoje(),))
    for item in itens:
        item["emprestados"] = int(item["quantidade_total"]) - int(item["quantidade_disponivel"])
        item["foto_url"] = url_foto("emprestimo", item["id"], item["foto_versao"])
        item["_busca"] = f"{item['codigo'] or ''} {item['item']}".lower()
        if int(item["quantidade_disponivel"]) > 0:
            item["situacao"] = f"Disponível ({item['quantidade_disponivel']})"
        elif item["previsao"]:
            item["situacao"] = f"Em uso — devolução prevista: {item['previsao'].strftime('%d/%m/%Y')}"
        else:
            item["situacao"] = "Em uso"
    return itens


def agenda_emprestimos():
    """{id do item: [períodos reservados/em uso/aguardando aprovação]} - como a reserva de salas."""
    dia_hoje = hoje()
    linhas = consultar("""
        SELECT item_id::text AS item, data_retirada, data_prevista, quantidade, coordenacao, 'APROVADO' AS tipo
        FROM emprestimo_registros WHERE status = 'EMPRESTADO'
        UNION ALL
        SELECT referencia_codigo, COALESCE(data_retirada, data_solicitacao::date), data_prevista, quantidade, coordenacao, 'PENDENTE'
        FROM solicitacoes_almoxarifado
        WHERE tipo = 'EMPRESTIMO' AND status = 'PENDENTE' AND data_prevista >= %s
        ORDER BY 2, 3;
    """, (dia_hoje,))
    agenda = {}
    for l in linhas:
        if l["tipo"] == "PENDENTE":
            situacao = "Aguardando aprovação"
        elif l["data_prevista"] < dia_hoje:
            situacao = "Em uso (devolução atrasada)"
        elif l["data_retirada"] <= dia_hoje:
            situacao = "Em uso"
        else:
            situacao = "Reservado"
        agenda.setdefault(l["item"], []).append({
            "periodo": texto_periodo(l["data_retirada"], l["data_prevista"]), "quantidade": int(l["quantidade"]),
            "coordenacao": l["coordenacao"] or "-", "situacao": situacao})
    return agenda


def pendencias_devolucao(usuario):
    """Quadro "Suas devoluções": o que a pessoa ainda precisa devolver."""
    linhas = consultar("""
        SELECT item_nome, quantidade, data_retirada, data_prevista FROM emprestimo_registros
        WHERE status = 'EMPRESTADO' AND (LOWER(email_pessoa) = LOWER(%s) OR (email_pessoa IS NULL AND LOWER(pessoa) = LOWER(%s)))
        ORDER BY data_prevista ASC, id ASC;
    """, (usuario["email"] or "", usuario["nome"] or ""))
    dia_hoje, atrasados = hoje(), 0
    for l in linhas:
        dias = (l["data_prevista"] - dia_hoje).days if l["data_prevista"] else None
        if dias is None:
            l["situacao"], l["classe"] = "Sem data prevista", ""
        elif dias < 0:
            l["situacao"], l["classe"] = f"Atrasado há {-dias} dia{'s' if -dias != 1 else ''}", "atraso"
            atrasados += 1
        elif dias == 0:
            l["situacao"], l["classe"] = "Vence hoje", "hoje"
        else:
            l["situacao"], l["classe"] = f"No prazo · faltam {dias} dia{'s' if dias != 1 else ''}", "prazo"
    if not linhas:
        return {"classe": "ok", "titulo": "Você não tem devoluções pendentes.", "texto": "Nenhum item emprestado em seu nome no momento.", "linhas": []}
    if atrasados:
        return {"classe": "atraso", "linhas": linhas,
                "titulo": f"Você tem {atrasados} {'devolução' if atrasados == 1 else 'devoluções'} em atraso",
                "texto": "Providencie a devolução ou fale com a Coordenação de Operação e Suporte se precisar de mais prazo."}
    return {"classe": "prazo", "linhas": linhas, "texto": "Lembre-se de devolver até a data prevista.",
            "titulo": f"Você tem {len(linhas)} {'item emprestado' if len(linhas) == 1 else 'itens emprestados'}, dentro do prazo"}


ABAS_EMPRESTIMO_ADMIN = [("itens", "Itens disponíveis", "inventory_2"), ("cadastrar", "Cadastrar item", "plus"),
                         ("saida", "Registrar saída", "saida"), ("devolucao", "Registrar devolução", "devolucao"),
                         ("historico", "Histórico", "history"), ("solicitar", "Fazer solicitação", "cart")]
ABAS_EMPRESTIMO_USUARIO = [("catalogo", "Itens disponíveis", "inventory_2"), ("solicitar", "Fazer solicitação (carrinho)", "cart")]


def acao_emprestimo_admin(acao, aba):
    form = request.form
    if acao == "cadastrar":
        nome, total = form.get("nome", "").strip(), ler_int(form.get("quantidade_total"))
        if not nome:
            return falha("O campo 'Nome do Item' é obrigatório!", aba=aba)
        if total < 1:
            return falha("A quantidade total deve ser pelo menos 1.", aba=aba)
        foto_item = processar_foto(request.files.get("foto"))
        try:
            executar("""INSERT INTO emprestimo_itens (codigo, item, quantidade_total, quantidade_disponivel, observacao, foto)
                        VALUES (%s, %s, %s, %s, %s, %s);""",
                     (form.get("codigo", "").strip() or None, nome, total, total, form.get("observacao", "").strip(),
                      psycopg2.Binary(foto_item) if foto_item else None))
            atualizar_disponivel_emprestimos()
            db().commit()
        except psycopg2.IntegrityError:
            return falha("Erro: Já existe um item de empréstimo com este mesmo Código/Patrimônio.", aba=aba)
        flash(f"Item '{nome}' cadastrado com sucesso para empréstimos!", "sucesso")
        return recarregar(aba=aba)
    if acao == "editar":
        item_id, nome, total = ler_int(form.get("id")), form.get("nome", "").strip(), ler_int(form.get("quantidade_total"))
        if not nome:
            return falha("O Nome do Item é obrigatório.", aba=aba, editar=item_id)
        comprometidos = int(consultar_um(
            "SELECT COALESCE(SUM(quantidade), 0) AS total FROM emprestimo_registros WHERE item_id = %s AND status = 'EMPRESTADO';",
            (item_id,))["total"])
        if total < max(1, comprometidos):
            return falha(f"Existem {comprometidos} unidade(s) emprestada(s) ou reservada(s). A quantidade total não pode ser menor que isso.",
                         aba=aba, editar=item_id)
        nova_foto = processar_foto(request.files.get("foto"))
        try:
            executar("UPDATE emprestimo_itens SET codigo = %s, item = %s, quantidade_total = %s, observacao = %s WHERE id = %s;",
                     (form.get("codigo", "").strip() or None, nome, total, form.get("observacao", "").strip(), item_id))
            if nova_foto is not None:
                executar("UPDATE emprestimo_itens SET foto = %s WHERE id = %s;", (psycopg2.Binary(nova_foto), item_id))
            elif form.get("remover_foto"):
                executar("UPDATE emprestimo_itens SET foto = NULL WHERE id = %s;", (item_id,))
            atualizar_disponivel_emprestimos()
            db().commit()
        except psycopg2.IntegrityError:
            return falha("Erro: Já existe outro item registrado com este mesmo Código/Patrimônio.", aba=aba, editar=item_id)
        flash(f"Item '{nome}' atualizado com sucesso!", "sucesso")
        return recarregar(aba=aba, editar=item_id)
    if acao == "excluir":
        item_id = ler_int(form.get("id"))
        em_uso = consultar_um("SELECT COUNT(*) AS total FROM emprestimo_registros WHERE item_id = %s AND status = 'EMPRESTADO';", (item_id,))
        if int(em_uso["total"]):
            return falha("Não é possível excluir este item pois existem unidades atualmente emprestadas pendentes de devolução.", aba=aba, editar=item_id)
        executar("DELETE FROM emprestimo_registros WHERE item_id = %s;", (item_id,))
        executar("DELETE FROM emprestimo_itens WHERE id = %s;", (item_id,))
        db().commit()
        flash("Item removido com sucesso!", "aviso")
        return recarregar(aba=aba)
    if acao == "saida":
        item_id, quantidade = ler_int(form.get("item_id")), ler_int(form.get("quantidade"))
        retirada, prevista = ler_data(form.get("data_retirada")), ler_data(form.get("data_prevista"))
        pessoa = consultar_um("SELECT nome, email FROM usuarios WHERE LOWER(email) = LOWER(%s);", (form.get("pessoa", ""),))
        item = consultar_um("SELECT id, item FROM emprestimo_itens WHERE id = %s FOR UPDATE;", (item_id,))
        if not pessoa:
            return falha("Escolha uma pessoa cadastrada. Se ela não aparecer, cadastre-a em Cadastros → Usuários.", aba=aba)
        if not item or quantidade < 1:
            return falha("Escolha o item e a quantidade.", aba=aba)
        if not retirada or not prevista or prevista < retirada:
            return falha("A data prevista de devolução não pode ser anterior à data de retirada!", aba=aba)
        livre = livres_no_periodo(retirada, prevista).get(item_id, 0)
        if quantidade > livre:
            return falha(f"Só há {livre} unidade(s) livre(s) de '{item['item']}' em {texto_periodo(retirada, prevista)} "
                         f"(já existem reservas nesse período). Veja a agenda do item em \"Fazer solicitação\".", aba=aba)
        executar("""INSERT INTO emprestimo_registros (item_id, item_nome, quantidade, pessoa, coordenacao, data_retirada, data_prevista, status, email_pessoa)
                    VALUES (%s, %s, %s, %s, %s, %s, %s, 'EMPRESTADO', %s);""",
                 (item_id, item["item"], quantidade, pessoa["nome"], form.get("coordenacao", ""), retirada, prevista, pessoa["email"]))
        atualizar_disponivel_emprestimos()
        db().commit()
        flash(f"Empréstimo registrado com sucesso para {pessoa['nome']}!", "sucesso")
        return recarregar(aba=aba)
    if acao == "devolucao":
        registro = consultar_um("SELECT * FROM emprestimo_registros WHERE id = %s AND status = 'EMPRESTADO' FOR UPDATE;", (ler_int(form.get("registro")),))
        quantidade, pessoa, data_dev = ler_int(form.get("quantidade")), form.get("pessoa", "").strip(), ler_data(form.get("data"), hoje())
        if not registro:
            return falha("Este empréstimo foi alterado por outra pessoa. Atualize a página e tente de novo.", aba=aba)
        if not pessoa:
            return falha("Preencha o nome da pessoa responsável pela devolução.", aba=aba)
        if quantidade < 1 or quantidade > int(registro["quantidade"]):
            return falha(f"A quantidade devolvida deve ser de 1 a {registro['quantidade']}.", aba=aba)
        if quantidade == int(registro["quantidade"]):
            executar("UPDATE emprestimo_registros SET status = 'DEVOLVIDO', data_devolucao = %s, responsavel_devolucao = %s WHERE id = %s;",
                     (data_dev, pessoa, registro["id"]))
        else:
            # Parte devolvida vira um registro DEVOLVIDO; o original fica com o que falta.
            executar("""INSERT INTO emprestimo_registros (item_id, item_nome, quantidade, pessoa, coordenacao, data_retirada, data_prevista,
                                                          data_devolucao, status, responsavel_devolucao, email_pessoa)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, %s, 'DEVOLVIDO', %s, %s);""",
                     (registro["item_id"], registro["item_nome"], quantidade, registro["pessoa"], registro["coordenacao"],
                      registro["data_retirada"], registro["data_prevista"], data_dev, pessoa, registro["email_pessoa"]))
            executar("UPDATE emprestimo_registros SET quantidade = quantidade - %s WHERE id = %s;", (quantidade, registro["id"]))
        atualizar_disponivel_emprestimos()
        db().commit()
        falta = int(registro["quantidade"]) - quantidade
        flash(f"Devolução de {quantidade} un. de '{registro['item_nome']}' registrada!"
              + (f" Ainda faltam {falta} un. emprestada(s) para {registro['pessoa']}." if falta else ""), "sucesso")
        return recarregar(aba=aba)
    return recarregar(aba=aba)


def solicitar_emprestimo(aba):
    usuario, form = usuario_atual(), request.form
    itens = ler_carrinho()
    retirada, prevista = ler_data(form.get("data_retirada")), ler_data(form.get("data_prevista"))
    atividade = form.get("atividade", "").strip()
    if not itens:
        return falha("Adicione ao menos um item ao carrinho.", aba=aba)
    if not atividade:
        return falha("O campo 'Atividade Associada' é obrigatório!", aba=aba)
    if not retirada or not prevista or prevista < retirada:
        return falha("A Data de Devolução não pode ser anterior à Data de Retirada!", aba=aba)
    if form.get("aceite") != "1":
        return falha("A solicitação de empréstimo somente será efetivada após a leitura e aceitação do Termo de Responsabilidade!", aba=aba)
    nomes = {l["id"]: l["item"] for l in consultar("SELECT id, item FROM emprestimo_itens;")}
    livres = livres_no_periodo(retirada, prevista)
    problemas = []
    for chave, quantidade in itens:
        item_id = ler_int(chave, None)
        if item_id not in nomes:
            problemas.append("um dos itens não existe mais")
        elif quantidade > livres.get(item_id, 0):
            problemas.append(f'"{nomes[item_id]}": pedido {quantidade}, disponível no período {livres.get(item_id, 0)}')
    if problemas:
        return falha("Alguns itens do carrinho não estão livres no período escolhido. Ajuste a quantidade ou as datas: " + "; ".join(problemas), aba=aba)
    lote = str(uuid.uuid4())
    for chave, quantidade in itens:
        executar("""
            INSERT INTO solicitacoes_almoxarifado
            (tipo, referencia_codigo, item_nome, quantidade, solicitante_nome, solicitante_email, coordenacao, data_retirada, data_prevista,
             atividade_associada, status, observacao, termo_aceito, data_aceite_termo, lote_id)
            VALUES ('EMPRESTIMO', %s, %s, %s, %s, %s, %s, %s, %s, %s, 'PENDENTE', %s, TRUE, CURRENT_TIMESTAMP, %s);
        """, (str(int(chave)), nomes[int(chave)], quantidade, usuario["nome"], usuario["email"], form.get("coordenacao", ""),
              retirada, prevista, atividade, form.get("observacao", "").strip(), lote))
    db().commit()
    flash("Sua solicitação foi encaminhada com sucesso!", "sucesso")
    return recarregar(aba=aba)


@app.route("/emprestimos", methods=["GET", "POST"])
@login_obrigatorio()
def emprestimos():
    usuario = usuario_atual()
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        try:
            if acao == "solicitar":
                return solicitar_emprestimo(aba)
            if not usuario["admin"]:
                flash("Essa ação é só para administradores.", "erro")
                return recarregar()
            return acao_emprestimo_admin(acao, aba)
        except ValueError as erro:
            return falha(str(erro), aba=aba)

    sincronizar_disponivel_emprestimos()
    abas = ABAS_EMPRESTIMO_ADMIN if usuario["admin"] else ABAS_EMPRESTIMO_USUARIO
    aba = request.args.get("aba", abas[0][0])
    if aba not in [a[0] for a in abas]:
        aba = abas[0][0]
    itens = itens_emprestimo()
    total, disponivel = sum(int(i["quantidade_total"]) for i in itens), sum(int(i["quantidade_disponivel"]) for i in itens)
    dados = {"itens": itens, "estatisticas": [("Tipos de materiais", len(itens)), ("Total no acervo", total),
                                              ("Disponíveis", disponivel), ("Emprestados", total - disponivel)]}
    if aba in ("catalogo", "solicitar"):
        dados["agenda"] = agenda_emprestimos()
    if aba == "solicitar":
        retirada = ler_data(retorno("data_retirada"), hoje())
        prevista = ler_data(retorno("data_prevista"), retirada)
        livres = livres_no_periodo(retirada, max(retirada, prevista))
        for item in itens:
            item["livre"] = livres.get(item["id"], 0) if prevista >= retirada else 0
        dados.update(retirada=retirada, prevista=prevista, livres=livres, pendencias=pendencias_devolucao(usuario))
    if aba == "itens" and usuario["admin"] and request.args.get("editar"):
        selecionado = next((i for i in itens if i["id"] == ler_int(request.args.get("editar"))), None)
        if selecionado:
            selecionado["comprometidos"] = int(consultar_um(
                "SELECT COALESCE(SUM(quantidade), 0) AS total FROM emprestimo_registros WHERE item_id = %s AND status = 'EMPRESTADO';",
                (selecionado["id"],))["total"])
        dados["editando"] = selecionado
    if aba == "saida":
        dados["usuarios"] = consultar("SELECT nome, email FROM usuarios ORDER BY nome;")
        dados["item_escolhido"] = ler_int(request.args.get("item"), None)
    if aba == "devolucao":
        dados["ativos"] = consultar("""SELECT id, item_nome, quantidade, pessoa, data_retirada, data_prevista
                                       FROM emprestimo_registros WHERE status = 'EMPRESTADO' ORDER BY data_retirada, id;""")
    if aba == "historico":
        dados["historico"] = com_busca(consultar("""
            SELECT id, item_nome, quantidade, pessoa, coordenacao, data_retirada, data_prevista, data_devolucao, status,
                   COALESCE(responsavel_devolucao, '-') AS responsavel_devolucao
            FROM emprestimo_registros ORDER BY id DESC;"""), "item_nome", "pessoa", "coordenacao", "status")
    return render_template("emprestimos.html", titulo="Empréstimo de Material", aba=aba, abas=abas,
                           coordenacoes=lista_coordenacoes(), hoje=hoje(), termo=TERMO_RESPONSABILIDADE, **dados)


# Mesmo texto do SIGAL em Streamlit.
TERMO_RESPONSABILIDADE = [
    ("", ["Ao solicitar o empréstimo de materiais por meio deste sistema, o(a) solicitante declara que leu, compreendeu e concorda com as condições estabelecidas neste Termo de Responsabilidade."]),
    ("1. DA UTILIZAÇÃO DO MATERIAL", [
        "O material solicitado deverá ser utilizado exclusivamente para atividades institucionais e de acordo com sua finalidade, observando-se as orientações de utilização, segurança e conservação aplicáveis.",
        "O(A) solicitante compromete-se a utilizar o material de forma adequada, zelando por sua integridade, conservação e segurança durante todo o período em que estiver sob sua responsabilidade."]),
    ("2. DAS RESPONSABILIDADES DO SOLICITANTE", [
        "Ao receber o material, o(a) solicitante compromete-se a:",
        "I – utilizar o material exclusivamente para a finalidade a que se destina;",
        "II – zelar pela guarda, conservação, integridade e segurança do material enquanto estiver sob sua responsabilidade;",
        "III – utilizar o material de acordo com suas características, finalidade e orientações fornecidas pela Administração;",
        "IV – não ceder, emprestar, transferir ou disponibilizar o material a terceiros sem autorização;",
        "V – devolver o material no prazo estabelecido e nas condições adequadas de uso, ressalvado o desgaste natural decorrente de sua utilização regular;",
        "VI – comunicar imediatamente à Coordenação de Operação e Suporte qualquer ocorrência relacionada ao material, incluindo dano, avaria, perda, extravio, furto, roubo, mau funcionamento ou qualquer outra eventualidade;",
        "VII – informar qualquer situação que possa comprometer a integridade, conservação ou funcionamento do material."]),
    ("3. DA RESPONSABILIDADE POR DANOS E MAU USO", [
        "O(A) solicitante declara estar ciente de que será responsável pela adequada utilização, guarda e conservação do material durante o período em que estiver sob sua responsabilidade.",
        "Em caso de dano, avaria ou perda decorrente de mau uso, utilização inadequada, negligência, imprudência ou descumprimento das orientações de utilização, o(a) solicitante deverá comunicar imediatamente o ocorrido à Coordenação de Operação e Suporte, para registro e avaliação das providências administrativas cabíveis.",
        "A responsabilidade do(a) solicitante não se aplica a danos decorrentes do desgaste natural pelo uso regular, de defeitos preexistentes ou de falhas decorrentes do funcionamento normal do material.",
        "As ocorrências serão analisadas pela Administração, considerando as circunstâncias do fato, as condições em que o material foi disponibilizado e a forma de utilização, para definição das providências cabíveis."]),
    ("4. DA COMUNICAÇÃO DE OCORRÊNCIAS", [
        "Qualquer eventualidade envolvendo o material deverá ser comunicada imediatamente à Coordenação de Operação e Suporte.",
        "A comunicação deverá ocorrer mesmo que o dano ou problema aparentemente não impeça a utilização do material, permitindo que a Administração registre a ocorrência e adote as providências necessárias.",
        "Em caso de perda, extravio, furto ou roubo, o(a) solicitante deverá comunicar o fato imediatamente e fornecer as informações necessárias para o devido registro e apuração da ocorrência."]),
    ("5. DA DEVOLUÇÃO", [
        "O material deverá ser devolvido dentro do prazo estabelecido na solicitação ou sempre que solicitado pela Administração.",
        "No momento da devolução, o material poderá ser submetido à conferência quanto à sua integridade, funcionamento, conservação e demais condições de uso.",
        "Constatada alguma ocorrência, a Administração poderá realizar a avaliação das condições do material e registrar as informações no sistema."]),
    ("6. DA CIÊNCIA E ACEITE", [
        "O(A) solicitante declara estar ciente de que a solicitação de empréstimo somente será efetivada após a leitura e aceitação deste Termo.",
        "Ao marcar a opção \"Li e concordo com o Termo de Responsabilidade\", o(a) solicitante declara que:",
        "• leu integralmente este Termo;",
        "• compreendeu suas responsabilidades;",
        "• compromete-se a utilizar e conservar adequadamente o material;",
        "• compromete-se a comunicar imediatamente qualquer eventualidade à Coordenação de Operação e Suporte;",
        "• está ciente de que poderá ser responsabilizado(a), nos termos aplicáveis, por danos decorrentes de mau uso, utilização inadequada, negligência, imprudência ou descumprimento das orientações de utilização.",
        "A aceitação eletrônica deste Termo ficará vinculada à respectiva solicitação de empréstimo, juntamente com o registro do usuário, data e horário do aceite."]),
]


# =============================================================================
# TELA: SOLICITAÇÕES (administrador aprova ou rejeita)
# =============================================================================
def tipo_visual(sol):
    if sol.get("tipo") == "EMPRESTIMO":
        return "Empréstimo"
    return "Livro" if sol.get("origem_estoque") == "LIVROS" else "Material"


def detalhe_solicitacao(sol):
    """Saldo do item (ou livres no período, se for empréstimo) e foto."""
    detalhe = {"saldo": None, "rotulo_saldo": "Disponível em estoque", "foto": None}
    if sol["tipo"] == "EMPRESTIMO":
        detalhe["rotulo_saldo"] = "Disponível no período"
        item_id = ler_int(sol["referencia_codigo"], None)
        item = consultar_um("SELECT quantidade_total, pg_column_size(foto) AS v FROM emprestimo_itens WHERE id = %s;", (item_id,))
        if item and sol["data_prevista"]:
            inicio = sol["data_retirada"] or hoje()
            detalhe["saldo"] = livres_no_periodo(inicio, max(inicio, sol["data_prevista"])).get(item_id, 0)
        if item:
            detalhe["foto"] = url_foto("emprestimo", item_id, item["v"])
    else:
        e = estoque(sol.get("origem_estoque"))
        extra = ", pg_column_size(foto) AS v" if sol.get("origem_estoque") == "LIVROS" else ""
        linha = consultar_um(f"SELECT quantidade{extra} FROM {e['produtos']} WHERE codigo = %s;", (sol["referencia_codigo"],))
        if linha:
            detalhe["saldo"] = linha["quantidade"]
            if extra:
                detalhe["foto"] = url_foto("livro", sol["referencia_codigo"], linha["v"])
    return detalhe


COLUNAS_HISTORICO_SOLICITACOES = [
    col("id", "Nº", "num"), col("tipo_visual", "Tipo"), col("item_nome", "Item"), col("quantidade", "Qtd", "num"),
    col("devolvido", "Devolvido", "num"), col("solicitante_nome", "Solicitante"), col("coordenacao", "Coordenação"),
    col("atividade_associada", "Atividade"), col("data_retirada", "Retirada", "data"), col("data_prevista", "Devolução", "data"),
    col("solicitado_em", "Solicitado em"), col("status", "Status", "status"), col("aprovador", "Decidido por"),
    col("decidido_em", "Decidido em"), col("justificativa_rejeicao", "Justificativa da reprovação")]


def formatar_solicitacoes(linhas):
    for s in linhas:
        s["tipo_visual"] = tipo_visual(s)
        s["solicitado_em"] = converter_para_horario_br(s["data_solicitacao"]).strftime("%d/%m/%Y %H:%M") if s.get("data_solicitacao") else "-"
        s["decidido_em"] = converter_para_horario_br(s["data_decisao"]).strftime("%d/%m/%Y %H:%M") if s.get("data_decisao") else "-"
        s["devolvido"] = s.get("quantidade_devolvida") if s["tipo"] == "MATERIAL" and s["status"] == "APROVADA" else None
    return com_busca(linhas, "id", "item_nome", "solicitante_nome", "coordenacao", "status", "tipo_visual")


def agrupar_pedidos(linhas):
    """Junta os itens enviados no mesmo carrinho (mesmo lote) em um único pedido."""
    pedidos, por_lote = [], {}
    for s in sorted(linhas, key=lambda x: x["id"]):
        chave = s.get("lote_id") or f"sol-{s['id']}"
        if chave not in por_lote:
            por_lote[chave] = dict(s, itens=[], _busca="")
            pedidos.append(por_lote[chave])
        por_lote[chave]["itens"].append(s)
    for p in pedidos:
        p["data_curta"] = converter_para_horario_br(p["data_solicitacao"]).strftime("%d/%m %H:%M") if p.get("data_solicitacao") else "-"
        p["_busca"] = " ".join(str(v) for v in [p["id"], p["solicitante_nome"], p["coordenacao"], p["tipo_visual"]]
                               + [i["item_nome"] for i in p["itens"]] if v)
    pedidos.sort(key=lambda p: p["itens"][-1]["id"], reverse=True)   # o número cresce com o tempo: mais recentes primeiro
    return pedidos


@app.route("/solicitacoes")
@login_obrigatorio(somente_admin=True)
def solicitacoes():
    sincronizar_disponivel_emprestimos()
    aba = request.args.get("aba", "pendentes")
    pendentes = formatar_solicitacoes(consultar(
        "SELECT * FROM solicitacoes_almoxarifado WHERE status = 'PENDENTE' ORDER BY data_solicitacao DESC, id DESC;"))
    pedidos = agrupar_pedidos(pendentes)
    indicadores = [("Pedidos pendentes", len(pedidos), "notifications"),
                   ("Materiais", sum(1 for p in pedidos if p["tipo_visual"] == "Material"), "inventory_2"),
                   ("Livros e empréstimos", sum(1 for p in pedidos if p["tipo_visual"] != "Material"), "menu_book")]
    dados = {}
    if aba == "historico":
        dados["historico"] = formatar_solicitacoes(consultar(
            "SELECT * FROM solicitacoes_almoxarifado WHERE status <> 'PENDENTE' ORDER BY id DESC;"))
    else:
        aba = "pendentes"
        escolhida = ler_int(request.args.get("id"), None)
        selecionada = next((p for p in pedidos if any(i["id"] == escolhida for i in p["itens"])), pedidos[0] if pedidos else None)
        if selecionada:
            for item in selecionada["itens"]:
                item["detalhe"] = detalhe_solicitacao(item)
                saldo = item["detalhe"]["saldo"]
                item["falta"] = saldo is None or saldo < int(item["quantidade"])
            selecionada["rotulo_saldo"] = "livres no período" if selecionada["tipo"] == "EMPRESTIMO" else "em estoque"
            if selecionada.get("data_aceite_termo"):
                selecionada["aceite_em"] = converter_para_horario_br(selecionada["data_aceite_termo"]).strftime("%d/%m/%Y %H:%M")
        dados["selecionada"] = selecionada
    return render_template("solicitacoes.html", titulo="Solicitações", aba=aba, pendentes=pedidos, indicadores=indicadores,
                           coordenacoes_pendentes=sorted({p["coordenacao"] for p in pedidos if p["coordenacao"]}),
                           colunas_historico=COLUNAS_HISTORICO_SOLICITACOES, **dados)


@app.route("/solicitacoes/<int:sol_id>/decidir", methods=["POST"])
@login_obrigatorio(somente_admin=True)
def decidir_solicitacao(sol_id):
    """Aprova ou rejeita o pedido inteiro (todos os itens do mesmo carrinho).
    Se faltar estoque de qualquer item, nada é aprovado e o sistema diz qual item falta."""
    usuario = usuario_atual()
    acao, justificativa = request.form.get("acao"), request.form.get("justificativa", "").strip()
    voltar = lambda: redirect(url_for("solicitacoes", id=sol_id))
    base = consultar_um("SELECT id, lote_id FROM solicitacoes_almoxarifado WHERE id = %s;", (sol_id,))
    itens = []
    if base:
        if base["lote_id"]:
            itens = consultar("""SELECT * FROM solicitacoes_almoxarifado WHERE lote_id = %s AND status = 'PENDENTE'
                                 ORDER BY id FOR UPDATE;""", (base["lote_id"],))
        else:
            itens = consultar("SELECT * FROM solicitacoes_almoxarifado WHERE id = %s AND status = 'PENDENTE' FOR UPDATE;", (sol_id,))
    if not itens:
        db().rollback()
        flash("Esta solicitação já foi decidida (talvez por outra pessoa).", "aviso")
        return redirect(url_for("solicitacoes"))
    primeiro = itens[0]
    nome_html = html.escape(primeiro["solicitante_nome"] or "")
    lista_html = "<ul>" + "".join(f"<li><b>{html.escape(i['item_nome'] or '')}</b> (Quantidade: {i['quantidade']})</li>" for i in itens) + "</ul>"
    varios = len(itens) > 1
    if acao == "rejeitar":
        if not justificativa:
            db().rollback()
            flash("Para rejeitar, é obrigatório informar a Justificativa da Reprovação!", "erro")
            guardar_retorno()
            return voltar()
        executar("""UPDATE solicitacoes_almoxarifado SET status = 'REJEITADA', data_decisao = CURRENT_TIMESTAMP, aprovador = %s,
                    justificativa_rejeicao = %s WHERE id = ANY(%s);""", (usuario["nome"], justificativa, [i["id"] for i in itens]))
        db().commit()
        enviar_email_em_segundo_plano(primeiro["solicitante_email"], "Solicitação Reprovada", f"""
            <p>Olá, {nome_html},</p>
            <p>Sua solicitação foi <b>reprovada</b>. {'Itens do pedido:' if varios else 'Item:'}</p>{lista_html}
            <p><b>Justificativa:</b> {html.escape(justificativa)}</p>
            <p>Atenciosamente,<br>Gestão de Almoxarifado NGI Carajás</p>""")
        flash(f"Pedido rejeitado ({len(itens)} itens) e usuário notificado por e-mail!" if varios
              else "Solicitação rejeitada e usuário notificado por e-mail!", "aviso")
        return redirect(url_for("solicitacoes"))
    if acao != "aprovar":
        db().rollback()
        return voltar()
    emprestimo = False
    for sol in itens:
        if sol["tipo"] == "MATERIAL":
            try:
                registrar_saida(sol.get("origem_estoque"), sol["referencia_codigo"], int(sol["quantidade"]), hoje(),
                                sol["solicitante_nome"], sol["coordenacao"])
            except ValueError:
                db().rollback()
                flash(f"Saldo insuficiente de \"{sol['item_nome']}\" para aprovar este pedido. Nada foi aprovado: "
                      "registre a entrada do material ou rejeite o pedido.", "erro")
                return voltar()
        else:
            emprestimo = True
            item_id = ler_int(sol["referencia_codigo"], None)
            # Trava o item: duas aprovações ao mesmo tempo não reservam a mesma unidade.
            item = consultar_um("SELECT id FROM emprestimo_itens WHERE id = %s FOR UPDATE;", (item_id,))
            retirada = sol["data_retirada"] or hoje()
            prevista = sol["data_prevista"]
            livre = livres_no_periodo(retirada, max(retirada, prevista)).get(item_id, 0) if item and prevista else 0
            if not item or livre < int(sol["quantidade"]):
                db().rollback()
                periodo = texto_periodo(retirada, prevista) if prevista else "período não informado"
                flash(f"\"{sol['item_nome']}\" não tem unidades livres suficientes em {periodo} (livres: {livre}). "
                      "Nada foi aprovado.", "erro")
                return voltar()
            executar("""INSERT INTO emprestimo_registros (item_id, item_nome, quantidade, pessoa, coordenacao, data_retirada, data_prevista, status, email_pessoa)
                        VALUES (%s, %s, %s, %s, %s, %s, %s, 'EMPRESTADO', %s);""",
                     (item_id, sol["item_nome"], sol["quantidade"], sol["solicitante_nome"], sol["coordenacao"], retirada, prevista, sol["solicitante_email"]))
    if emprestimo:
        atualizar_disponivel_emprestimos()
    executar("UPDATE solicitacoes_almoxarifado SET status = 'APROVADA', data_decisao = CURRENT_TIMESTAMP, aprovador = %s WHERE id = ANY(%s);",
             (usuario["nome"], [i["id"] for i in itens]))
    db().commit()
    if emprestimo:
        retirada = primeiro["data_retirada"] or hoje()
        assunto = "Solicitação de Empréstimo Aprovada"
        texto = (f"<p>{'Os itens estão reservados' if varios else 'O item está reservado'} para você no período de "
                 f"<b>{texto_periodo(retirada, primeiro['data_prevista'])}</b> e "
                 f"{'poderão' if varios else 'poderá'} ser {'retirados' if varios else 'retirado'} no Almoxarifado "
                 f"a partir de {retirada.strftime('%d/%m/%Y')}.</p>")
        mensagem = "Empréstimo aprovado e usuário notificado por e-mail!"
        tipo_pedido = "solicitação de empréstimo"
    else:
        assunto = "Solicitação de Material Aprovada"
        texto = f"<p>{'Os materiais já estão disponíveis' if varios else 'O material já está disponível'} para retirada no Almoxarifado.</p>"
        mensagem = "Solicitação aprovada e usuário notificado por e-mail!"
        tipo_pedido = "solicitação"
    if varios:
        mensagem = f"Pedido aprovado ({len(itens)} itens) e usuário notificado por e-mail!"
    enviar_email_em_segundo_plano(primeiro["solicitante_email"], assunto, f"""
        <p>Olá, {nome_html},</p>
        <p>Sua {tipo_pedido} foi <b>aprovada</b>. {'Itens do pedido:' if varios else 'Item:'}</p>{lista_html}
        {texto}
        <p>Atenciosamente,<br>Gestão de Almoxarifado NGI Carajás</p>""")
    flash(mensagem, "sucesso")
    return redirect(url_for("solicitacoes"))


# =============================================================================
# TELA: MINHAS SOLICITAÇÕES
# =============================================================================
COLUNAS_MINHAS = [col("id", "Nº", "num"), col("tipo_visual", "Tipo"), col("item_nome", "Item"), col("quantidade", "Qtd", "num"),
                  col("devolvido", "Devolvido ao almoxarifado", "num"), col("atividade_associada", "Atividade"),
                  col("data_retirada", "Retirada", "data"), col("data_prevista", "Devolução", "data"),
                  col("solicitado_em", "Solicitado em"), col("status", "Status", "status"), col("decidido_em", "Decidido em"),
                  col("justificativa_rejeicao", "Justificativa da reprovação")]


@app.route("/minhas-solicitacoes")
@login_obrigatorio()
def minhas_solicitacoes():
    linhas = formatar_solicitacoes(consultar(
        "SELECT * FROM solicitacoes_almoxarifado WHERE LOWER(solicitante_email) = LOWER(%s) ORDER BY id DESC;", (usuario_atual()["email"],)))
    return render_template("minhas.html", titulo="Minhas Solicitações", linhas=linhas,
                           pendentes=[l for l in linhas if l["status"] == "PENDENTE"], colunas=COLUNAS_MINHAS)


@app.route("/minhas-solicitacoes/<int:sol_id>/cancelar", methods=["POST"])
@login_obrigatorio()
def cancelar_solicitacao(sol_id):
    alterados = executar("""UPDATE solicitacoes_almoxarifado SET status = 'CANCELADA', data_decisao = CURRENT_TIMESTAMP
                            WHERE id = %s AND LOWER(solicitante_email) = LOWER(%s) AND status = 'PENDENTE';""",
                         (sol_id, usuario_atual()["email"]))
    db().commit()
    flash("Solicitação cancelada com sucesso." if alterados else "Esta solicitação não pode mais ser cancelada.",
          "sucesso" if alterados else "aviso")
    return redirect(url_for("minhas_solicitacoes"))


# =============================================================================
# TELA: RELATÓRIOS
# =============================================================================
PERIODOS = [("todo", "Todo o período"), ("mes", "Este mês"), ("trimestre", "Este trimestre"), ("ano", "Este ano")]


def inicio_do_periodo(periodo):
    dia = hoje()
    if periodo == "mes":
        return dia.replace(day=1)
    if periodo == "trimestre":
        return dia.replace(month=((dia.month - 1) // 3) * 3 + 1, day=1)
    if periodo == "ano":
        return dia.replace(month=1, day=1)
    return None


@app.route("/relatorios")
@login_obrigatorio(somente_admin=True)
def relatorios():
    sincronizar_disponivel_emprestimos()
    periodo = request.args.get("periodo", "todo")
    inicio = inicio_do_periodo(periodo)
    filtro_sol, filtro_mov = ("WHERE data_solicitacao >= %s", "AND data::date >= %s") if inicio else ("", "")
    p1 = (inicio,) if inicio else ()
    estoque_total = consultar_um("SELECT COALESCE(SUM(quantidade), 0) AS itens, COALESCE(SUM(quantidade * COALESCE(valor_unitario, 0)), 0) AS valor FROM produtos;")
    total_sol = consultar_um(f"SELECT COUNT(*) AS t FROM solicitacoes_almoxarifado {filtro_sol};", p1)["t"]
    total_saidas = consultar_um(f"SELECT COUNT(*) AS t FROM movimentacoes WHERE tipo = 'Saída' {filtro_mov};", p1)["t"]
    total_mov = consultar_um(f"SELECT COUNT(*) AS t FROM movimentacoes {filtro_mov.replace('AND', 'WHERE')};", p1)["t"]
    por_categoria = consultar("""SELECT COALESCE(categoria, 'Sem categoria') AS nome, SUM(COALESCE(quantidade, 0)) AS total
                                FROM produtos GROUP BY 1 ORDER BY 2 DESC;""")
    por_coordenacao = consultar(f"""
        SELECT coordenacao AS nome, COUNT(*) AS total FROM (
            SELECT COALESCE(coordenacao, 'Não informado') AS coordenacao FROM solicitacoes_almoxarifado {filtro_sol}
            UNION ALL
            SELECT COALESCE(coordenacao, 'Não informado') FROM movimentacoes WHERE tipo = 'Saída' {filtro_mov}
        ) unificado GROUP BY coordenacao ORDER BY total DESC;""", p1 + p1)
    tipos = {l["tipo"]: l["t"] for l in consultar(
        f"SELECT tipo, COUNT(*) AS t FROM movimentacoes {filtro_mov.replace('AND', 'WHERE')} GROUP BY tipo;", p1)}
    emp = consultar_um("SELECT COALESCE(SUM(quantidade_total), 0) AS total, COALESCE(SUM(quantidade_disponivel), 0) AS disp FROM emprestimo_itens;")
    backups = consultar("SELECT id, criado_em, tabelas, registros, enviado_para, situacao_email FROM backups_sistema ORDER BY criado_em DESC;")
    for grafico in (por_categoria, por_coordenacao):
        maior = max([int(l["total"]) for l in grafico] or [1]) or 1
        for linha in grafico:
            linha["largura"] = round(100 * int(linha["total"]) / maior, 1)
    return render_template(
        "relatorios.html", titulo="Relatórios", periodo=periodo, periodos=PERIODOS, backups=backups,
        kpis=[("Itens em estoque", filtro_numero(estoque_total["itens"])), ("Valor total em estoque", filtro_moeda(estoque_total["valor"])),
              ("Total de solicitações", filtro_numero(total_sol + total_saidas)), ("Total de movimentações", filtro_numero(total_mov))],
        por_categoria=por_categoria, por_coordenacao=por_coordenacao,
        movimentos={"entradas": tipos.get("Entrada", 0), "saidas": tipos.get("Saída", 0)},
        emprestimo={"emprestado": int(emp["total"]) - int(emp["disp"]), "disponivel": int(emp["disp"])},
        hora_backup=HORA_BACKUP_AUTOMATICO_NGI, backups_guardados=BACKUPS_GUARDADOS_NGI)


def planilha(abas):
    """Monta um Excel: {nome da aba: (colunas, linhas)}."""
    from openpyxl import Workbook
    from openpyxl.styles import Font, PatternFill
    from openpyxl.utils import get_column_letter
    livro = Workbook()
    livro.remove(livro.active)
    for nome, (colunas, linhas) in abas.items():
        folha = livro.create_sheet(nome[:31])
        folha.append(colunas)
        for linha in linhas:
            folha.append([valor_para_excel(v) for v in linha])
        for indice, coluna in enumerate(colunas, start=1):
            celula = folha.cell(row=1, column=indice)
            celula.font = Font(bold=True, color="FFFFFF")
            celula.fill = PatternFill("solid", fgColor="147746")
            folha.column_dimensions[get_column_letter(indice)].width = min(45, max(12, len(str(coluna)) + 4))
        folha.freeze_panes = "A2"
    if not livro.sheetnames:
        livro.create_sheet("Vazio")
    destino = io.BytesIO()
    livro.save(destino)
    return destino.getvalue()


def valor_para_excel(valor):
    from openpyxl.cell.cell import ILLEGAL_CHARACTERS_RE
    if isinstance(valor, datetime) and valor.tzinfo:
        return valor.replace(tzinfo=None)
    if isinstance(valor, (memoryview, bytes)):
        return None
    if isinstance(valor, (dict, list, uuid.UUID)):
        return str(valor)
    if isinstance(valor, str):
        return ILLEGAL_CHARACTERS_RE.sub("", valor)
    return valor


def baixar_excel(conteudo, nome_arquivo):
    resposta = Response(conteudo, mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    resposta.headers["Content-Disposition"] = f'attachment; filename="{nome_arquivo}"'
    resposta.headers["Cache-Control"] = "no-store"
    return resposta


@app.route("/relatorios/excel")
@login_obrigatorio(somente_admin=True)
def relatorio_excel():
    def tabela(sql):
        with db().cursor() as cursor:
            cursor.execute(sql)
            return [d[0] for d in cursor.description], cursor.fetchall()
    abas = {
        "Estoque": tabela('SELECT codigo AS "Código", item AS "Item", quantidade AS "Quantidade", categoria AS "Categoria", valor_unitario AS "Valor Unitário" FROM produtos ORDER BY codigo;'),
        "Movimentações": tabela('SELECT data AS "Data", tipo AS "Tipo", codigo AS "Código", item AS "Item", quantidade AS "Quantidade", responsavel AS "Responsável", coordenacao AS "Coordenação" FROM movimentacoes ORDER BY id DESC;'),
        "Solicitações": tabela("""SELECT tipo AS "Tipo", item_nome AS "Item", quantidade AS "Quantidade", solicitante_nome AS "Solicitante",
               solicitante_email AS "E-mail", coordenacao AS "Coordenação", atividade_associada AS "Atividade",
               to_char(data_solicitacao AT TIME ZONE 'UTC' AT TIME ZONE 'America/Sao_Paulo', 'DD/MM/YYYY HH24:MI') AS "Data Solicitação",
               status AS "Status", COALESCE(aprovador, '-') AS "Decidido Por", COALESCE(justificativa_rejeicao, '-') AS "Justificativa Reprovação"
               FROM solicitacoes_almoxarifado ORDER BY id DESC;"""),
        "Empréstimos": tabela("""SELECT item_nome AS "Item", quantidade AS "Quantidade", pessoa AS "Pessoa", coordenacao AS "Coordenação",
               data_retirada AS "Data Retirada", data_prevista AS "Previsão Devolução", data_devolucao AS "Devolução Real", status AS "Status"
               FROM emprestimo_registros ORDER BY id DESC;"""),
    }
    abas = {nome: dados for nome, dados in abas.items() if dados[1]}
    return baixar_excel(planilha(abas), f"Relatorio_Almoxarifado_{hoje().strftime('%Y%m%d')}.xlsx")


@app.route("/relatorios/backup/<int:backup_id>")
@login_obrigatorio(somente_admin=True)
def baixar_backup(backup_id):
    linha = consultar_um("SELECT arquivo, criado_em FROM backups_sistema WHERE id = %s;", (backup_id,))
    if not linha or linha["arquivo"] is None:
        abort(404)
    return baixar_excel(bytes(linha["arquivo"]), f"Backup_SIGAL_{linha['criado_em'].strftime('%Y%m%d_%H%M')}.xlsx")


# =============================================================================
# TELAS: CADASTROS (produtos, categorias, coordenações e usuários)
# =============================================================================
@app.route("/cadastros/produtos", methods=["GET", "POST"])
@login_obrigatorio(somente_admin=True)
def cad_produtos():
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        if acao == "cadastrar":
            # Novos materiais do almoxarifado geral começam com saldo 0 (entram por "Registro de entrada").
            codigo, nome = request.form.get("codigo", "").strip(), request.form.get("nome", "").strip()
            if not codigo or not nome:
                return falha("Preencha todos os campos!", aba=aba)
            valor = ler_valor(request.form.get("valor"))
            if valor is None:
                return falha("Valor unitário inválido.", aba=aba)
            try:
                executar("INSERT INTO produtos (codigo, item, quantidade, categoria, valor_unitario) VALUES (%s, %s, 0, %s, %s);",
                         (codigo, nome, request.form.get("categoria") or None, valor))
                db().commit()
            except psycopg2.IntegrityError:
                return falha(f"Erro! Código {codigo} já existe.", aba=aba)
            flash(f"Sucesso! {nome} adicionado.", "sucesso")
            return recarregar(aba=aba)
        return acoes_cadastro_produto("GERAL", acao, aba, "almoxarifado", "Almoxarifado") or recarregar(aba=aba)
    aba = request.args.get("aba", "novo")
    produtos = com_busca(consultar(
        "SELECT codigo, item, COALESCE(quantidade, 0) AS quantidade, categoria, COALESCE(valor_unitario, 0) AS valor_unitario FROM produtos ORDER BY codigo;"),
        "codigo", "item", "categoria")
    selecionado = None
    if aba == "editar" and produtos:
        codigo = request.args.get("codigo")
        selecionado = next((p for p in produtos if p["codigo"] == codigo), produtos[0])
    return render_template("cad_produtos.html", titulo="Cadastro de Produtos", aba=aba, produtos=produtos, selecionado=selecionado,
                           categorias=[l["nome"] for l in consultar("SELECT nome FROM categorias ORDER BY nome;")])


@app.route("/cadastros/categorias", methods=["GET", "POST"])
@login_obrigatorio(somente_admin=True)
def cad_categorias():
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        nome, original = request.form.get("nome", "").strip(), request.form.get("original", "")
        try:
            if acao == "cadastrar":
                if not nome:
                    return falha("Digite o nome da categoria.", aba=aba)
                executar("INSERT INTO categorias (nome) VALUES (%s);", (nome,))
                flash("Categoria adicionada!", "sucesso")
            elif acao == "editar":
                if not nome:
                    return falha("O nome não pode ficar vazio.", aba=aba, nome=original)
                executar("UPDATE categorias SET nome = %s WHERE nome = %s;", (nome, original))
                # Os produtos acompanham o novo nome da categoria.
                executar("UPDATE produtos SET categoria = %s WHERE categoria = %s;", (nome, original))
                flash("Atualizado!", "sucesso")
                db().commit()
                return recarregar(aba=aba, nome=nome)
            elif acao == "excluir":
                executar("DELETE FROM categorias WHERE nome = %s;", (original,))
                flash("Removida.", "aviso")
            db().commit()
        except psycopg2.IntegrityError:
            return falha("Esta categoria já existe.", aba=aba)
        return recarregar(aba=aba)
    categorias = [l["nome"] for l in consultar("SELECT nome FROM categorias ORDER BY nome;")]
    aba = request.args.get("aba", "nova")
    selecionada = request.args.get("nome") if request.args.get("nome") in categorias else (categorias[0] if categorias else None)
    return render_template("cad_categorias.html", titulo="Cadastro de Categorias", aba=aba, categorias=categorias, selecionada=selecionada)


@app.route("/cadastros/coordenacoes", methods=["GET", "POST"])
@login_obrigatorio(somente_admin=True)
def cad_coordenacoes():
    if request.method == "POST":
        acao, aba = request.form.get("acao"), request.form.get("aba") or None
        sigla, nome, original = request.form.get("sigla", "").strip().upper(), request.form.get("nome", "").strip(), request.form.get("original", "")
        try:
            if acao == "cadastrar":
                if not sigla or not nome:
                    return falha("Preencha todos os campos!", aba=aba)
                executar("INSERT INTO coordenacoes (sigla, nome) VALUES (%s, %s);", (sigla, nome))
                flash("Coordenação registrada!", "sucesso")
            elif acao == "editar":
                if not sigla or not nome:
                    return falha("Preencha a sigla e o nome.", aba=aba, sigla=original)
                executar("UPDATE coordenacoes SET sigla = %s, nome = %s WHERE sigla = %s;", (sigla, nome, original))
                db().commit()
                flash("Atualizada!", "sucesso")
                return recarregar(aba=aba, sigla=sigla)
            elif acao == "excluir":
                executar("DELETE FROM coordenacoes WHERE sigla = %s;", (original,))
                flash("Removida.", "aviso")
            db().commit()
        except psycopg2.IntegrityError:
            return falha("Esta Sigla já está cadastrada.", aba=aba)
        return recarregar(aba=aba)
    coordenacoes = com_busca(consultar("SELECT sigla, nome FROM coordenacoes ORDER BY sigla;"), "sigla", "nome")
    aba = request.args.get("aba", "nova")
    selecionada = next((c for c in coordenacoes if c["sigla"] == request.args.get("sigla")), coordenacoes[0] if coordenacoes else None)
    return render_template("cad_coordenacoes.html", titulo="Cadastro de Coordenações", aba=aba, coordenacoes=coordenacoes, selecionada=selecionada)


@app.route("/cadastros/usuarios", methods=["GET", "POST"])
@login_obrigatorio(somente_admin=True)
def cad_usuarios():
    usuario = usuario_atual()
    if request.method == "POST":
        acao, aba, form = request.form.get("acao"), request.form.get("aba") or None, request.form
        nome, email, perfil = form.get("nome", "").strip(), form.get("email", "").strip().lower(), form.get("perfil", "Usuário Comum")
        if perfil not in ("Administrador", "Usuário Comum"):
            perfil = "Usuário Comum"
        if acao == "cadastrar":
            if not nome or not email:
                return falha("Preencha o Nome e o E-mail!", aba=aba)
            senha = form.get("senha", "") or "123"
            try:
                executar("INSERT INTO usuarios (nome, email, senha, perfil, coordenacao, trocar_senha) VALUES (%s, %s, %s, %s, %s, %s);",
                         (nome, email, gerar_hash_senha(senha), perfil, form.get("coordenacao") or None, senha_fraca_ngi(senha)))
                db().commit()
            except psycopg2.IntegrityError:
                return falha("Este e-mail já está cadastrado.", aba=aba)
            if perfil == "Administrador":
                funcoes = ("• Acessar todas as funcionalidades do sistema;<br>• Cadastrar e gerenciar produtos, categorias, usuários e coordenações;<br>"
                           "• Registrar movimentações de estoque (entradas e saídas);<br>• Gerenciar empréstimos de materiais;<br>"
                           "• Aprovar ou rejeitar solicitações de usuários;<br>• Acessar relatórios e dashboards completos do sistema.")
            else:
                funcoes = ("• Realizar solicitações de itens disponíveis no estoque do Almoxarifado;<br>"
                           "• Solicitar o empréstimo de materiais disponíveis;<br>• Acompanhar suas solicitações diretamente pelo sistema.")
            endereco = request.url_root.rstrip("/")
            sucesso, erro = enviar_email_notificacao(email, "Seu acesso ao Sistema de Gestão de Almoxarifado NGI Carajás", f"""
                <p>Olá, {html.escape(nome)}!</p><p>Seja bem-vindo(a)!</p>
                <p>Seu acesso ao sistema foi criado com sucesso. A partir de agora, você poderá:</p><p>{funcoes}</p>
                <p><b>Login:</b> {html.escape(email)}<br><b>Senha:</b> {html.escape(senha)}</p>
                <p>Acesse o sistema pelo link: <a href="{endereco}">{endereco}</a></p>
                <p>Recomendamos que altere sua senha no primeiro acesso.</p>
                <p>Em caso de dúvidas, estamos à disposição. Seja bem-vindo(a)!</p>""")
            if sucesso:
                flash("Usuário registrado com sucesso! E-mail de boas-vindas enviado.", "sucesso")
            else:
                flash(f"Usuário registrado, mas o e-mail de boas-vindas falhou. Erro técnico: {erro}", "aviso")
            return recarregar(aba=aba)
        original = form.get("original", "")
        if acao == "editar":
            if not nome or not email:
                return falha("Preencha o Nome e o E-mail!", aba=aba, email=original)
            nova_senha = form.get("senha", "")
            try:
                executar("UPDATE usuarios SET nome = %s, email = %s, perfil = %s, coordenacao = %s WHERE email = %s;",
                         (nome, email, perfil, form.get("coordenacao") or None, original))
                if nova_senha:
                    # Senha nova fraca definida pelo administrador: a pessoa troca no próximo acesso.
                    executar("UPDATE usuarios SET senha = %s, trocar_senha = %s WHERE email = %s;",
                             (gerar_hash_senha(nova_senha), senha_fraca_ngi(nova_senha), email))
                db().commit()
            except psycopg2.IntegrityError:
                return falha("Este e-mail já está cadastrado.", aba=aba, email=original)
            flash("Atualizado!", "sucesso")
            return recarregar(aba=aba, email=email)
        if acao == "excluir":
            if original.lower() == str(usuario["email"]).lower():
                return falha("Você não pode excluir o seu próprio usuário.", aba=aba, email=original)
            executar("DELETE FROM usuarios WHERE email = %s;", (original,))
            db().commit()
            flash("Removido.", "aviso")
        return recarregar(aba=aba)
    usuarios = com_busca(consultar("SELECT nome, email, perfil, coordenacao FROM usuarios ORDER BY nome;"), "nome", "email", "perfil", "coordenacao")
    aba = request.args.get("aba", "novo")
    selecionado = next((u for u in usuarios if u["email"] == request.args.get("email")), usuarios[0] if usuarios else None)
    return render_template("cad_usuarios.html", titulo="Cadastro de Usuários", aba=aba, usuarios=usuarios,
                           selecionado=selecionado, coordenacoes=lista_coordenacoes())


# =============================================================================
# ROTINAS AUTOMÁTICAS (lembrete de devolução em atraso e backup diário)
# =============================================================================
# Rodam sozinhas em segundo plano, a cada 30 minutos. Uma trava no banco
# garante que só um servidor execute por vez, e cada uma roda 1x por dia.
TABELAS_FORA_DO_BACKUP_NGI = {"sessoes_login", "recuperacoes_senha", "config_sistema", "backups_sistema"}
BACKUPS_GUARDADOS_NGI = 7          # quantos backups diários ficam guardados no sistema
HORA_BACKUP_AUTOMATICO_NGI = 6     # a partir de que hora (Brasília) o backup do dia é feito
INTERVALO_ROTINAS_NGI = 1800       # segundos entre uma verificação e outra (30 min)
_rotinas_iniciadas = False


def verificar_e_notificar_emprestimos_atrasados(conexao):
    try:
        with conexao.cursor() as cursor:
            hoje_str = hoje().isoformat()
            cursor.execute("SELECT valor FROM config_sistema WHERE chave = 'ultima_verificacao_atrasados';")
            registro = cursor.fetchone()
            if registro and registro[0] == hoje_str:
                return  # já rodou hoje
            cursor.execute("""
                SELECT er.id, er.item_nome, er.quantidade, er.pessoa, COALESCE(er.email_pessoa, u.email), er.data_prevista
                FROM emprestimo_registros er LEFT JOIN usuarios u ON LOWER(u.nome) = LOWER(er.pessoa)
                WHERE er.status = 'EMPRESTADO' AND er.data_prevista < %s
                  AND (er.ultimo_lembrete_enviado IS NULL OR er.ultimo_lembrete_enviado < %s)
                  AND COALESCE(er.email_pessoa, u.email) IS NOT NULL;
            """, (hoje(), hoje()))
            for reg_id, item_nome, quantidade, pessoa, email_pessoa, data_prevista in cursor.fetchall():
                dias_atraso = (hoje() - data_prevista).days
                sucesso, _ = enviar_email_notificacao(email_pessoa, "Lembrete: devolução de material em atraso", f"""
                    <p>Olá, {html.escape(pessoa or '')},</p>
                    <p>Este é um lembrete automático de que o item abaixo, emprestado pelo Almoxarifado, está com a devolução em atraso:</p>
                    <p><b>Item:</b> {html.escape(item_nome or '')}<br><b>Quantidade:</b> {quantidade}<br><b>Data prevista de devolução:</b>
                    {data_prevista.strftime('%d/%m/%Y')} ({dias_atraso} dia(s) de atraso)</p>
                    <p>Pedimos que providencie a devolução o quanto antes, ou entre em contato com a Coordenação de Operação e Suporte caso precise de mais prazo.</p>""")
                if sucesso:
                    cursor.execute("UPDATE emprestimo_registros SET ultimo_lembrete_enviado = %s WHERE id = %s;", (hoje(), reg_id))
            cursor.execute("""INSERT INTO config_sistema (chave, valor) VALUES ('ultima_verificacao_atrasados', %s)
                              ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor;""", (hoje_str,))
        conexao.commit()
    except Exception as erro:
        conexao.rollback()
        print(f"[LEMBRETE ATRASO] Erro ao verificar empréstimos atrasados: {erro}")


def gerar_backup_excel(conexao, gerado_por="Backup automático"):
    """Uma aba por tabela do banco. Ficam de fora: fotos, senhas e sessões."""
    with conexao.cursor() as cursor:
        cursor.execute("""SELECT table_name, column_name, data_type FROM information_schema.columns
                          WHERE table_schema = 'public' ORDER BY table_name, ordinal_position;""")
        colunas_por_tabela = {}
        for tabela, coluna, tipo in cursor.fetchall():
            if tabela in TABELAS_FORA_DO_BACKUP_NGI or tipo == "bytea" or (tabela == "usuarios" and coluna == "senha"):
                continue
            colunas_por_tabela.setdefault(tabela, []).append(coluna)
        abas, resumo = {}, []
        for tabela, colunas in colunas_por_tabela.items():
            lista = ", ".join('"' + c.replace('"', '""') + '"' for c in colunas)
            cursor.execute(f'SELECT {lista} FROM "{tabela}";')
            linhas = cursor.fetchall()
            abas[tabela] = (colunas, linhas)
            resumo.append((tabela, len(linhas)))
    agora_br = datetime.now(ZoneInfo("America/Sao_Paulo")).strftime("%d/%m/%Y %H:%M")
    capa = [["Backup do SIGAL — NGI Carajás"], [f"Gerado em {agora_br} ({gerado_por})"],
            ["Não incluídos por segurança: fotos, senhas e sessões de login."], [], ["Tabela", "Registros"]] + [list(r) for r in resumo]
    arquivo = planilha({"Resumo": (["Resumo"], capa), **abas})
    return arquivo, sum(total for _, total in resumo), len(resumo)


def destinatarios_backup(conexao):
    lista = [e.strip() for e in os.environ.get("BACKUP_EMAILS", "").replace(";", ",").split(",") if e.strip()]
    if lista:
        return lista
    with conexao.cursor() as cursor:
        cursor.execute("SELECT email FROM usuarios WHERE perfil = 'Administrador' AND email IS NOT NULL AND email <> 'admin@ngi.com';")
        return [linha[0] for linha in cursor.fetchall()]


def executar_backup_automatico(conexao, forcar=False):
    agora = datetime.now(ZoneInfo("America/Sao_Paulo"))
    hoje_str = agora.date().isoformat()
    try:
        with conexao.cursor() as cursor:
            cursor.execute("SELECT valor FROM config_sistema WHERE chave = 'ultimo_backup_automatico';")
            registro = cursor.fetchone()
        conexao.rollback()
        if not forcar and ((registro and registro[0] == hoje_str) or agora.hour < HORA_BACKUP_AUTOMATICO_NGI):
            return False
        arquivo, registros, tabelas = gerar_backup_excel(conexao)
        nome_arquivo = f"Backup_SIGAL_{agora.strftime('%Y%m%d_%H%M')}.xlsx"
        destinos = destinatarios_backup(conexao)
        enviados, falhas = [], []
        for destino in destinos:
            sucesso, erro = enviar_email_notificacao(destino, f"Backup diário do SIGAL — {agora.strftime('%d/%m/%Y')}", f"""
                <p>Segue em anexo o backup automático do Sistema de Gestão de Almoxarifado (SIGAL), gerado em {agora.strftime('%d/%m/%Y às %H:%M')}.</p>
                <p><b>Tabelas:</b> {tabelas}<br><b>Registros:</b> {registros}</p>
                <p>Guarde este arquivo em local seguro. Fotos, senhas e sessões de login não fazem parte do backup.</p>""",
                anexos=[(nome_arquivo, arquivo)])
            (enviados if sucesso else falhas).append(destino if sucesso else f"{destino}: {erro}")
        if not destinos:
            situacao = "sem destinatário configurado"
        elif falhas and not enviados:
            situacao = "falha: " + "; ".join(falhas)[:300]
        else:
            situacao = "enviado"
        with conexao.cursor() as cursor:
            cursor.execute("""INSERT INTO backups_sistema (criado_em, arquivo, tabelas, registros, enviado_para, situacao_email)
                              VALUES (%s, %s, %s, %s, %s, %s);""",
                           (agora.replace(tzinfo=None), psycopg2.Binary(arquivo), tabelas, registros, ", ".join(enviados) or "—", situacao))
            cursor.execute("DELETE FROM backups_sistema WHERE id NOT IN (SELECT id FROM backups_sistema ORDER BY criado_em DESC LIMIT %s);",
                           (BACKUPS_GUARDADOS_NGI,))
            cursor.execute("""INSERT INTO config_sistema (chave, valor) VALUES ('ultimo_backup_automatico', %s)
                              ON CONFLICT (chave) DO UPDATE SET valor = EXCLUDED.valor;""", (hoje_str,))
        conexao.commit()
        print(f"[BACKUP] Backup diário gerado ({tabelas} tabelas, {registros} registros) - e-mail: {situacao}")
        return True
    except Exception as erro:
        conexao.rollback()
        print(f"[BACKUP] Erro no backup automático: {erro}")
        return False


def rodar_rotinas_uma_vez():
    conexao = None
    try:
        conexao = psycopg2.connect(endereco_banco(), connect_timeout=10)
        with conexao.cursor() as trava:
            trava.execute("SELECT pg_try_advisory_lock(684217903);")   # mesma trava do SIGAL em Streamlit
            pode_executar = trava.fetchone()[0]
        conexao.commit()
        if pode_executar:
            try:
                verificar_e_notificar_emprestimos_atrasados(conexao)
                executar_backup_automatico(conexao)
            finally:
                with conexao.cursor() as trava:
                    trava.execute("SELECT pg_advisory_unlock(684217903);")
                conexao.commit()
    except Exception as erro:
        print(f"[ROTINAS] Falha no processamento em segundo plano: {type(erro).__name__}: {erro}")
    finally:
        if conexao is not None:
            try:
                conexao.close()
            except Exception:
                pass


def iniciar_rotinas():
    """Liga o relógio interno uma vez por servidor."""
    global _rotinas_iniciadas
    if _rotinas_iniciadas or os.environ.get("ROTINAS_DESLIGADAS"):
        return
    _rotinas_iniciadas = True

    def relogio():
        time.sleep(20)   # deixa o sistema terminar de subir
        while True:
            rodar_rotinas_uma_vez()
            time.sleep(INTERVALO_ROTINAS_NGI)
    threading.Thread(target=relogio, name="sigal-rotinas", daemon=True).start()


# =============================================================================
# PÁGINAS DE ERRO
# =============================================================================
@app.errorhandler(404)
def nao_encontrado(_erro):
    return render_template("erro.html", titulo="Página não encontrada",
                           mensagem="O endereço digitado não existe no SIGAL."), 404


@app.errorhandler(500)
def erro_interno(erro):
    print(f"[ERRO] {erro!r}")
    return render_template("erro.html", titulo="Algo deu errado",
                           mensagem="Não foi possível concluir a operação. Tente de novo em instantes."), 500


# =============================================================================
# VISUAL (CSS) - mesmas cores, fonte e componentes do SIGAL em Streamlit
# =============================================================================
CSS_SIGAL = r"""
[hidden] { display: none !important; }
a.indicador.clicavel { text-decoration: none; color: inherit; cursor: pointer; transition: border-color .15s, box-shadow .15s; }
a.indicador.clicavel:hover { border-color: #e3a1a9; box-shadow: 0 4px 14px -8px rgba(186, 52, 69, .45); }
a.indicador.clicavel.ativo { border-color: #ba3445; box-shadow: inset 0 0 0 1px #ba3445; }
.indicador-link { display: inline-flex; align-items: center; gap: 2px; margin-top: 4px; font-size: 12.5px; font-weight: 700; color: #ba3445; }
.indicador-link svg { width: 14px; height: 14px; }
.filtro-ativo { display: flex; align-items: center; gap: 8px; background: #fdf0f1; border: 1px solid #f0c3c8; color: #8f2232; border-radius: 9px; padding: 9px 12px; margin-bottom: 14px; font-size: 14px; }
.filtro-ativo svg { width: 18px; height: 18px; flex: none; }
.filtro-ativo a { margin-left: auto; font-weight: 700; color: #8f2232; white-space: nowrap; }
:root {
  --verde: #147746; --verde-escuro: #0d6036; --verde-claro: #e9f4ee;
  --menu: #092e24; --menu-hover: #164335; --menu-ativo: #194b38; --menu-linha: #2c5a49;
  --texto: #182b28; --texto-titulo: #122820; --texto-suave: #6a7b73;
  --fundo: #f6f8f7; --borda: #e1e8e3; --branco: #fff;
  --vermelho: #bd2535; --vermelho-claro: #ffedef;
}
* { box-sizing: border-box; }
html, body { margin: 0; padding: 0; }
body { font-family: 'Manrope', -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, Arial, sans-serif;
  color: var(--texto); background: var(--fundo); font-size: 14px; line-height: 1.5; -webkit-font-smoothing: antialiased; }
a { color: var(--verde); }
.icone { width: 20px; height: 20px; flex: 0 0 auto; display: inline-block; vertical-align: middle; }

/* ---------- Estrutura: menu lateral + conteúdo ---------- */
.app { display: flex; min-height: 100vh; }
.menu-lateral { position: fixed; inset: 0 auto 0 0; width: 280px; background: var(--menu);
  border-right: 1px solid var(--menu-hover); padding: 26px 16px; overflow-y: auto; z-index: 30;
  display: flex; flex-direction: column; }
.conteudo { flex: 1; margin-left: 280px; padding: 40px 32px 48px; min-width: 0; }
.perfil { display: flex; gap: 10px; align-items: center; padding: 0 6px 16px; margin: 0 0 20px; border-bottom: 1px solid #305145; }
.avatar { flex: 0 0 36px; height: 36px; display: grid; place-items: center; background: #187746; color: #fff;
  border-radius: 50%; font-weight: 700; font-size: 13px; }
.perfil-nome { color: #eff6f2; font-size: 13px; font-weight: 600; overflow-wrap: anywhere; }
.perfil-cargo { color: #a9c2b5; font-size: 11px; margin-top: 2px; }
.marca { display: flex; gap: 12px; align-items: center; margin: 0 4px 25px; }
.marca-icone { width: 42px; height: 42px; display: grid; place-items: center; border-radius: 12px; background: #164b35; color: #7acb88; font-size: 24px; }
.marca-nome { font-size: 21px; font-weight: 800; color: #fff; letter-spacing: -.5px; line-height: 1.2; }
.marca-sub { font-size: 11px; color: #adc7ba; margin-top: 2px; }
.menu { display: flex; flex-direction: column; gap: 2px; }
.menu a, .menu summary { display: flex; align-items: center; gap: 12px; padding: 9px 12px; min-height: 40px;
  border-radius: 7px; border-left: 3px solid transparent; color: #e3eee8; text-decoration: none; font-size: 13px;
  font-weight: 500; cursor: pointer; list-style: none; transition: background .12s; }
.menu summary::-webkit-details-marker { display: none; }
.menu a .icone, .menu summary .icone { color: #afcdbd; width: 19px; height: 19px; }
.menu a:hover, .menu summary:hover { background: var(--menu-hover); }
.menu a.ativo { background: var(--menu-ativo); border-left-color: #55bd75; color: #fff; font-weight: 700; }
.menu a.ativo .icone { color: #fff; }
.menu .badge { margin-left: auto; background: #55bd75; color: #062a1d; font-size: 11px; font-weight: 800;
  padding: 1px 8px; border-radius: 10px; }
.menu details summary .seta { margin-left: auto; width: 18px; height: 18px; color: #cfe0d6; transition: transform .15s; }
.menu details[open] summary .seta { transform: rotate(180deg); }
.submenu { margin: 2px 0 6px 21px; padding-left: 14px; border-left: 1px solid var(--menu-linha); display: flex; flex-direction: column; gap: 1px; }
.submenu a { min-height: 36px; padding: 7px 12px; }
.menu-separador { border-top: 1px solid #234e40; margin: 10px 0 6px; }
.barra-topo { display: none; }
.fundo-menu { display: none; }

/* ---------- Cabeçalho das telas ---------- */
.trilha { font-size: 12px; color: #718379; margin-bottom: 20px; }
.cabecalho { padding: 0 0 24px; margin-bottom: 24px; border-bottom: 1px solid #e0e7e3; }
.cabecalho h1 { color: var(--texto-titulo); font-size: 30px; font-weight: 800; letter-spacing: -1px; margin: 0; line-height: 1.25; }
.cabecalho p { color: var(--texto-suave); margin: 9px 0 0; font-size: 14px; }

/* ---------- Cartões e indicadores ---------- */
.cartao { background: var(--branco); border: 1px solid var(--borda); border-radius: 12px; padding: 22px; margin-bottom: 22px; }
.cartao-titulo h2 { margin: 0; font-size: 23px; font-weight: 800; color: #172b22; letter-spacing: -.3px; }
.cartao-titulo p { margin: 5px 0 16px; font-size: 14px; color: #74867a; }
.indicadores { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 18px; margin: 8px 0 22px; }
.indicador { display: flex; align-items: center; gap: 20px; padding: 24px; min-height: 132px; background: #fff;
  border: 1px solid #e5ece7; border-radius: 12px; box-shadow: 0 3px 12px #15372605; }
.indicador-icone { flex: 0 0 64px; height: 64px; display: grid; place-items: center; border-radius: 13px; background: #eaf5e7; color: #17803f; }
.indicador-icone svg { width: 34px; height: 34px; }
.indicador-icone.alerta { background: var(--vermelho-claro); color: var(--vermelho); }
.indicador-icone.mov { background: #e6f7ed; color: #11794a; }
.indicador-rotulo { font-size: 15px; color: #53675c; line-height: 1.4; }
.indicador-valor { font-size: 36px; font-weight: 800; color: #147348; line-height: 1.2; margin-top: 8px; }
.indicador-valor.alerta { color: var(--vermelho); }

/* ---------- Formulários ---------- */
.campos { display: grid; gap: 14px; }
.campos.duas { grid-template-columns: 2fr 1fr; }
.campo label { display: block; font-size: 14px; font-weight: 500; color: #31443a; margin-bottom: 6px; }
.campo input, .campo select, .campo textarea { width: 100%; min-height: 42px; padding: 9px 12px; font: inherit; font-size: 14px;
  color: var(--texto); background: #fff; border: 1px solid #dce5df; border-radius: 8px; outline: none; transition: border .12s, box-shadow .12s; }
.campo input:focus, .campo select:focus, .campo textarea:focus { border-color: var(--verde); box-shadow: 0 0 0 3px #14774618; }
.botao { display: inline-flex; align-items: center; justify-content: center; gap: 8px; min-height: 42px; padding: 0 18px;
  font: inherit; font-size: 14px; font-weight: 600; border-radius: 8px; border: 1px solid #d5ded8; background: #fff;
  color: var(--texto); cursor: pointer; text-decoration: none; transition: background .12s, border .12s; }
.botao:hover { background: #f1f5f2; }
.botao.primario { background: var(--verde); border-color: var(--verde); color: #fff; }
.botao.primario:hover { background: var(--verde-escuro); border-color: var(--verde-escuro); }
.botao.largo { width: 100%; }
.botao.link { border: 0; background: none; color: #187246; text-decoration: underline; min-height: 32px; padding: 0; font-weight: 500; font-size: 13px; }

/* ---------- Avisos ---------- */
.avisos { display: flex; flex-direction: column; gap: 10px; margin-bottom: 18px; }
.aviso { display: flex; gap: 10px; align-items: flex-start; padding: 12px 14px; border-radius: 10px; font-size: 14px;
  border: 1px solid; }
.aviso .icone { margin-top: 1px; }
.aviso.sucesso { background: #edf7f0; border-color: #cfe7d7; color: #16603a; }
.aviso.erro { background: #fff3f3; border-color: #f2caca; color: #9f1f1f; }
.aviso.aviso { background: #fffaf0; border-color: #f0dfb8; color: #7a5300; }
.aviso.info { background: #eef5fb; border-color: #cfe0ef; color: #1d4f7a; }

/* ---------- Tabela ---------- */
.tabela-caixa { border: 1px solid var(--borda); border-radius: 10px; overflow: auto; max-height: 560px; background: #fff; }
table.tabela { width: 100%; border-collapse: collapse; font-size: 14px; }
.tabela th { position: sticky; top: 0; background: #f6f9f7; color: #5d7066; font-size: 12px; font-weight: 700; text-align: left;
  padding: 11px 14px; border-bottom: 1px solid var(--borda); white-space: nowrap; cursor: pointer; user-select: none; }
.tabela th::after { content: "↕"; margin-left: 5px; color: #b3c1b8; font-size: 11px; }
.tabela th[data-ordem="asc"]::after { content: "↑"; color: var(--verde); }
.tabela th[data-ordem="desc"]::after { content: "↓"; color: var(--verde); }
.tabela th.num, .tabela td.num { text-align: right; }
.tabela td { padding: 10px 14px; border-bottom: 1px solid #eef2ef; color: #334b3e; }
.tabela tbody tr:hover td { background: #f8fbf9; }
.tabela tr.zerado td { background: rgba(198, 40, 40, .08); color: #c62828; font-weight: 700; }
.tabela .codigo { color: var(--verde); font-weight: 700; font-size: 13px; }
.tabela-rodape { display: flex; justify-content: space-between; align-items: center; margin-top: 10px; font-size: 12px; color: var(--texto-suave); }
.vazio { padding: 28px; text-align: center; color: var(--texto-suave); }
.legenda-zerado { display: inline-flex; align-items: center; gap: 6px; }
.legenda-zerado i { width: 10px; height: 10px; border-radius: 3px; background: #f5d4d4; display: inline-block; }

/* ---------- Tela "em migração" ---------- */
.em-breve { text-align: center; padding: 48px 24px; }
.selo { color: var(--verde); background: var(--verde-claro); width: 84px; height: 84px; border-radius: 20px;
  display: inline-grid; place-items: center; }
.selo .icone { width: 42px; height: 42px; }
.selo.erro { color: var(--vermelho); background: var(--vermelho-claro); }
.em-breve h2 { font-size: 22px; margin: 18px 0 6px; color: #172b22; }
.em-breve p { color: var(--texto-suave); max-width: 520px; margin: 0 auto 20px; }

/* ---------- Telas de acesso (login, senha) ---------- */
.acesso { min-height: 100vh; display: flex; background: #fcfcfa; }
.acesso-foto { position: fixed; inset: 0 auto 0 0; width: 55%; background-color: #0b3024; background-size: cover; background-position: center;
  display: flex; flex-direction: column; justify-content: space-between; padding: 42px clamp(32px, 4vw, 72px); color: #fff; }
.acesso-marca { align-self: flex-start; display: flex; align-items: center; gap: 12px; padding: 12px 18px; border: 1px solid #ffffff60;
  border-radius: 16px; background: #ffffff12; font-size: 18px; }
.acesso-marca svg { width: 28px; height: 28px; }
.acesso-mensagem { margin-top: auto; padding-top: 90px; }
.acesso-sobre { color: #ebf6ee; font-size: 12px; font-weight: 600; letter-spacing: 3px; margin-bottom: 18px; }
.acesso-foto h1 { font-family: Georgia, 'Times New Roman', serif; font-weight: 600; font-size: clamp(38px, 4.7vw, 76px);
  line-height: 1.04; letter-spacing: -1.5px; margin: 0 0 20px; }
.acesso-foto p { color: #acdfbd; font-size: clamp(16px, 1.5vw, 23px); line-height: 1.5; max-width: 530px; margin: 0; }
.acesso-traco { width: 54px; height: 3px; background: #38ae76; margin: 24px 0 36px; }
.acesso-legenda { color: #d5e8dc; font-size: 11px; letter-spacing: 2px; }
.acesso-credito { position: absolute; right: 14px; bottom: 12px; font-size: 12px; font-weight: 500; text-shadow: 0 1px 3px #000; }
.acesso-painel { width: 45%; margin-left: 55%; padding: 36px clamp(28px, 4vw, 80px); display: flex; flex-direction: column; justify-content: center; }
.acesso-caixa { width: 100%; max-width: 520px; margin: 0 auto; }
.acesso-titulo { text-align: center; margin-bottom: 22px; }
.acesso-titulo img { display: block; width: 135px; height: auto; margin: 0 auto 22px; }
.acesso-titulo h2 { font-family: Georgia, 'Times New Roman', serif; color: #0b3024; font-size: clamp(30px, 2.9vw, 46px);
  font-weight: 700; letter-spacing: -1px; margin: 0 0 8px; line-height: 1.15; }
.acesso-titulo h2 span { color: var(--verde); }
.acesso-titulo p { color: #63766b; font-size: 15px; margin: 0; }
.acesso .campo label { color: #344f43; font-weight: 600; }
.acesso .campo input { min-height: 50px; border-radius: 10px; border-color: #d3dcd5; font-size: 15px; }
.acesso .botao.primario { min-height: 52px; border-radius: 10px; font-size: 16px; font-weight: 700; box-shadow: 0 6px 16px #0d573720; }
.acesso-esqueci { text-align: right; margin-top: 8px; }
.acesso-restrito { display: flex; gap: 8px; align-items: center; justify-content: center; color: #7a897f; font-size: 12px; margin: 18px 0; }
.acesso-restrito svg { width: 16px; height: 16px; }
.acesso-rodape { border-top: 1px solid #e1e7e2; padding-top: 18px; text-align: center; color: #839087; font-size: 11px; margin-top: 20px; }
.acesso-logos { display: block; width: 100%; height: auto; margin: 32px auto 0; }
.acesso-simples { max-width: 460px; margin: 0 auto; padding: 64px 20px; }
.acesso-simples .cartao { padding: 28px; }
.acesso-simples h2 { display: flex; align-items: center; gap: 8px; font-size: 22px; margin: 0 0 6px; color: #172b22; }
.acesso-simples h2 .icone { color: var(--verde); width: 24px; height: 24px; }
.acesso-simples p.sub { color: var(--texto-suave); margin: 0 0 20px; }
.acesso-simples .logo { display: block; width: 200px; margin: 0 auto 26px; }

/* ---------- Telas médias e celular ---------- */
@media (max-width: 1100px) {
  .indicador { gap: 12px; padding: 18px; }
  .indicador-icone { flex-basis: 48px; height: 48px; }
  .indicador-rotulo { font-size: 13px; }
}
@media (max-width: 900px) {
  .menu-lateral { transform: translateX(-100%); transition: transform .2s ease; }
  body.menu-aberto .menu-lateral { transform: none; box-shadow: 4px 0 24px #00000030; }
  body.menu-aberto .fundo-menu { display: block; position: fixed; inset: 0; background: #0006; z-index: 25; }
  .conteudo { margin-left: 0; padding: 76px 16px 32px; }
  .barra-topo { display: flex; align-items: center; gap: 10px; position: fixed; inset: 0 0 auto 0; height: 58px; padding: 0 12px;
    background: var(--menu); color: #fff; z-index: 20; }
  .barra-topo button { background: none; border: 0; color: #fff; width: 42px; height: 42px; display: grid; place-items: center; cursor: pointer; border-radius: 8px; }
  .barra-topo button:hover { background: var(--menu-hover); }
  .barra-topo .icone { width: 26px; height: 26px; }
  .barra-topo strong { font-size: 17px; font-weight: 800; }
  .cabecalho h1 { font-size: 25px; }
}
@media (max-width: 850px) {
  .acesso { flex-direction: column; }
  .acesso-foto { position: relative; width: 100%; min-height: 240px; padding: 24px; }
  .acesso-mensagem { padding-top: 35px; }
  .acesso-foto h1 { font-size: 34px; }
  .acesso-foto h1 br, .acesso-sobre, .acesso-legenda, .acesso-traco, .acesso-foto p { display: none; }
  .acesso-painel { width: 100%; margin: 0; padding: 24px; }
  .acesso-titulo img { width: 100px; margin-bottom: 16px; }
}
@media (max-width: 640px) {
  .indicadores { grid-template-columns: 1fr; gap: 10px; }
  .indicador { min-height: 96px; }
  .indicador-valor { font-size: 28px; margin-top: 4px; }
  .campos.duas { grid-template-columns: 1fr; }
  .cartao { padding: 14px; }
  .cartao-titulo h2 { font-size: 20px; }
  .tabela th, .tabela td { padding: 9px 10px; }
  .tabela .some-celular { display: none; }
}

/* ---------- Abas das telas ---------- */
.abas { display: flex; gap: 2px; border-bottom: 1px solid #dfe7e1; margin: 0 0 22px; overflow-x: auto; scrollbar-width: thin; }
.abas a { display: flex; align-items: center; gap: 7px; padding: 11px 14px; color: #61766a; text-decoration: none; font-size: 13px;
  font-weight: 500; white-space: nowrap; border-bottom: 3px solid transparent; margin-bottom: -1px; border-radius: 6px 6px 0 0; }
.abas a .icone { width: 17px; height: 17px; }
.abas a:hover { background: #edf4ef; }
.abas a.ativa { color: #126239; font-weight: 700; border-bottom-color: #187746; background: #edf4ef; }

/* ---------- Formulários em grade ---------- */
.grade { display: grid; gap: 14px 16px; grid-template-columns: repeat(2, minmax(0, 1fr)); }
.grade.tres { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.grade .inteira { grid-column: 1 / -1; }
.acoes-form { display: flex; gap: 10px; flex-wrap: wrap; margin-top: 18px; align-items: center; }
.campo small.ajuda { display: block; color: var(--texto-suave); font-size: 12px; margin-top: 5px; }
.campo input[type=file] { padding: 8px; background: #fbfcfb; }
.campo input:disabled, .campo select:disabled { background: #f3f5f4; color: #8a9790; }
.botao.suave { background: rgba(20, 119, 70, .12); border-color: rgba(20, 119, 70, .4); color: #145d3b; }
.botao.suave:hover { background: rgba(20, 119, 70, .22); }
.botao.perigo { color: #b42323; border-color: #f0c5c5; }
.botao.perigo:hover { background: #fff1f1; }
.botao.pequeno { min-height: 32px; padding: 0 12px; font-size: 13px; }
.botao .icone { width: 18px; height: 18px; }
.botao:disabled { opacity: .55; cursor: not-allowed; }
.nota { color: var(--texto-suave); font-size: 13px; margin: 0 0 14px; }
.check { display: flex; gap: 10px; align-items: flex-start; font-size: 14px; cursor: pointer; }
.check input { width: 18px; height: 18px; accent-color: var(--verde); margin-top: 2px; flex: 0 0 auto; }
.filtros { margin-bottom: 14px; }
.subtitulo { font-size: 17px; font-weight: 800; color: #172b22; margin: 4px 0 12px; }

/* ---------- Selos de situação ---------- */
.selo-status { display: inline-block; padding: 3px 9px; border-radius: 20px; font-size: 12px; font-weight: 700; white-space: nowrap;
  background: #eef1ef; color: #4d5d54; }
.selo-status.ok { background: #e3f2e9; color: #17693f; }
.selo-status.pendente { background: #fff3d6; color: #8a5a00; }
.selo-status.ruim { background: #fde4e4; color: #b42323; }
.selo-status.neutro { background: #eceeed; color: #555; }
.selo-status.info { background: #e8f0fb; color: #285293; }
.selo-status.roxo { background: #efeafb; color: #66439a; }

/* ---------- Carrinho em passos ---------- */
.passo { display: flex; align-items: center; gap: 10px; font-size: 15px; font-weight: 700; color: #172b22; margin: 22px 0 10px; }
.passo b { flex: 0 0 26px; height: 26px; border-radius: 50%; background: var(--verde); color: #fff; display: grid; place-items: center; font-size: 13px; }
.passo small { font-weight: 500; color: var(--texto-suave); font-size: 13px; }
.cartao-titulo + .passo { margin-top: 4px; }
.carr-campo-busca { margin-bottom: 12px; }
.carr-sem-resultado { margin: -4px 0 10px; color: #ba3445; }
.linha-add { display: grid; grid-template-columns: minmax(0, 3fr) minmax(90px, 1fr) auto; gap: 12px; align-items: end; }
.carr-lista { border: 1px solid var(--borda); border-radius: 10px; background: #f8fbf9; overflow: hidden; }
.carr-lista table { width: 100%; border-collapse: collapse; font-size: 14px; }
.carr-lista th { text-align: left; font-size: 12px; color: #6a7b73; padding: 9px 12px; border-bottom: 1px solid var(--borda); }
.carr-lista td { padding: 8px 12px; border-bottom: 1px solid #edf1ee; }
.carr-lista tr:last-child td { border-bottom: 0; }
.carr-lista td.cod { color: var(--verde); font-weight: 700; font-size: 13px; width: 90px; }
.carr-lista td.qtd, .carr-lista th.qtd { text-align: center; width: 70px; font-weight: 700; }
.carr-lista td.rem { width: 110px; text-align: right; }
.carr-lista tr.excede td { background: #fff4f4; color: #9f1f1f; }
.carr-lista .alerta-linha { display: block; font-size: 12px; font-weight: 500; }
.carr-vazio { padding: 16px; color: var(--texto-suave); font-size: 14px; text-align: center; }
.carr-enviar { margin-top: 18px; }
.toasts { position: fixed; right: 18px; bottom: 18px; display: flex; flex-direction: column; gap: 8px; z-index: 60; }
.toast { background: #163d2c; color: #fff; padding: 11px 16px; border-radius: 10px; font-size: 14px; box-shadow: 0 8px 24px #0003;
  animation: surgir .2s ease; max-width: 340px; }
@keyframes surgir { from { opacity: 0; transform: translateY(8px); } }

/* ---------- Cartões de catálogo (livros e empréstimos) ---------- */
.grade-cartoes { display: grid; grid-template-columns: repeat(auto-fill, minmax(215px, 1fr)); gap: 16px; }
.cartao-item { background: #fff; border: 1px solid #e0e7e3; border-radius: 12px; padding: 12px; display: flex; flex-direction: column; min-width: 0; }
.cartao-item .foto { position: relative; height: 165px; border-radius: 8px; background: #f2f5f2; display: grid; place-items: center; overflow: hidden;
  color: #829187; font-size: 13px; }
.cartao-item .foto img { max-width: 100%; max-height: 100%; object-fit: contain; }
.cartao-item .foto .selo-status { position: absolute; top: 8px; right: 8px; }
.cartao-item .nome { font-weight: 700; font-size: 14px; color: #1c3027; margin: 10px 0 4px; line-height: 1.4; min-height: 39px;
  display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; }
.cartao-item .meta { font-size: 12px; color: #7b8b82; }
.cartao-item .numeros { display: grid; grid-template-columns: repeat(3, 1fr); gap: 6px; border-top: 1px solid #eef2ef; margin-top: 10px; padding-top: 8px; }
.cartao-item .numeros span { font-size: 11px; color: #617269; }
.cartao-item .numeros b { display: block; font-size: 17px; color: #233e2d; }
.cartao-item .rodape-livro { display: flex; justify-content: space-between; border-top: 1px solid #eef2ef; margin-top: 10px; padding-top: 9px; font-size: 13px; color: #54665b; }
.cartao-item .obs { font-size: 12px; color: #6a7b73; margin-top: 8px; overflow-wrap: anywhere; }
.cartao-item .acoes { display: flex; gap: 8px; margin-top: auto; padding-top: 12px; }
.cartao-item .acoes .botao { flex: 1; }
.alternar-visao { display: inline-flex; border: 1px solid #d5ded8; border-radius: 8px; overflow: hidden; }
.alternar-visao button { border: 0; background: #fff; padding: 9px 14px; font: inherit; font-size: 13px; cursor: pointer; color: #4d5d54; }
.alternar-visao button.ativo { background: var(--verde); color: #fff; font-weight: 600; }
.barra-catalogo { display: grid; grid-template-columns: minmax(0, 1fr) auto; gap: 12px; align-items: end; margin-bottom: 14px; }

/* ---------- Mini indicadores ---------- */
.mini-indicadores { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 22px; }
.mini-indicadores.tres { grid-template-columns: repeat(3, minmax(0, 1fr)); }
.mini-indicador { display: flex; align-items: center; gap: 14px; background: #fff; border: 1px solid #dce5df; border-radius: 10px; padding: 16px 18px; }
.mini-indicador .icone { width: 44px; height: 44px; padding: 10px; border-radius: 10px; background: #e8f4ed; color: #17693f; flex: 0 0 auto; }
.mini-indicador span { font-size: 13px; color: #63756b; display: block; }
.mini-indicador strong { display: block; font-size: 26px; color: #153d2a; font-weight: 800; line-height: 1.2; }
.mini-indicador.alerta .icone { background: #fff0f1; color: #d6424e; }
.mini-indicador.alerta strong { color: #b73042; }

/* ---------- Quadro "Suas devoluções" ---------- */
.pendencias { border: 1px solid #cfe3d6; background: #f1f8f3; border-left: 4px solid var(--verde); border-radius: 0; padding: 14px 16px; margin: 0 0 18px; }
.pendencias b { display: block; font-size: 15px; color: #123d28; }
.pendencias > span { display: block; font-size: 13px; color: #5c6f64; margin-top: 3px; }
.pendencias.prazo { background: #fffaf0; border-color: #f0dfb8; border-left-color: #c58a00; }
.pendencias.atraso { background: #fff4f4; border-color: #f2caca; border-left-color: #c62828; }
.pendencias.atraso b { color: #9f1f1f; }
.pendencias table { width: 100%; border-collapse: collapse; margin-top: 10px; font-size: 13px; background: #fff; }
.pendencias th { text-align: left; font-size: 11px; color: #6a7b73; padding: 7px 10px; border-bottom: 1px solid #e6ece8; }
.pendencias td { padding: 8px 10px; border-bottom: 1px solid #f0f3f1; }
.tag-prazo { font-size: 12px; font-weight: 700; padding: 3px 9px; border-radius: 20px; background: #e8f4ed; color: #17693f; white-space: nowrap; }
.tag-prazo.hoje { background: #fff1d6; color: #8a5a00; }
.tag-prazo.atraso { background: #fde4e4; color: #b42323; }

/* ---------- Termo de responsabilidade ---------- */
details.termo { border: 1px solid var(--borda); border-radius: 10px; background: #fbfcfb; margin: 16px 0; }
details.termo summary { padding: 12px 16px; cursor: pointer; font-weight: 600; display: flex; align-items: center; gap: 8px; color: #244335; }
.termo-texto { max-height: 340px; overflow: auto; padding: 0 18px 16px; font-size: 13px; color: #33463c; }
.termo-texto h4 { margin: 14px 0 6px; font-size: 13px; color: #172b22; }
.termo-texto p { margin: 0 0 8px; }

/* ---------- Solicitações: lista e detalhe lado a lado ---------- */
.area-solicitacoes { display: grid; grid-template-columns: minmax(0, 1.8fr) minmax(300px, 1fr); gap: 18px; align-items: start; }
.lista-sol { background: #fff; border: 1px solid #dfe7e2; border-radius: 11px; overflow: hidden; }
.lista-sol .cab, .linha-sol { display: grid; grid-template-columns: minmax(0, 1.6fr) minmax(0, 1.6fr) 104px 92px; gap: 12px; padding: 0 14px; align-items: center; }
.lista-sol .cab { padding-top: 10px; padding-bottom: 10px; }
.rolar-sol { max-height: max(300px, calc(100vh - 480px)); overflow-y: auto; }
.detalhe-sol form { margin-top: 14px; }
.rolar-sol table { width: 100%; border-collapse: collapse; }
.rolar-sol td { padding: 0; }
.linha-sol { height: 44px; }
.linha-sol .quem { display: flex; align-items: baseline; gap: 8px; min-width: 0; }
.linha-sol .quem strong, .linha-sol .oque { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.linha-sol .quem small { flex: none; }
.linha-sol .mais { font-style: normal; color: var(--verde); font-weight: 700; font-size: 11px; background: var(--verde-claro); padding: 1px 6px; border-radius: 10px; }
.linha-sol .quando { color: #6a7b73; font-size: 12px; white-space: nowrap; }
.itens-sol { border: 1px solid #e1e8e3; border-radius: 9px; margin-top: 8px; max-height: 260px; overflow-y: auto; }
.itens-sol div { display: flex; justify-content: space-between; gap: 10px; padding: 8px 10px; border-bottom: 1px solid #eef2ef; font-size: 13px; }
.itens-sol div:last-child { border-bottom: 0; }
.itens-sol div > span:last-child { white-space: nowrap; }
.itens-sol small { color: #6a7b73; }
.itens-sol .falta { background: var(--vermelho-claro); }
.itens-sol .falta small { color: var(--vermelho); font-weight: 700; }
.alerta-falta { color: var(--vermelho); display: flex; gap: 6px; align-items: center; margin-top: 8px; }
.lista-sol .cab { background: #f8faf9; border-bottom: 1px solid #e4ebe6; font-size: 12px; font-weight: 700; color: #55675d; }
.linha-sol { border-bottom: 1px solid #edf1ee; border-left: 3px solid transparent; text-decoration: none; color: #354d41; font-size: 13px; }
.linha-sol:hover { background: #f6faf7; }
.linha-sol.ativa { background: #edf6f0; border-left-color: var(--verde); }
.linha-sol strong { color: #244335; }
.linha-sol small { color: #6a7b73; }
.detalhe-sol { background: #fff; border: 1px solid #dfe7e2; border-radius: 11px; padding: 20px; position: sticky; top: 20px; min-width: 0; }
.detalhe-sol .num { display: flex; align-items: center; gap: 12px; margin-bottom: 12px; }
.detalhe-sol .num strong { font-size: 28px; color: #182e23; }
.detalhe-sol .pessoa { font-weight: 700; font-size: 14px; color: #213d2c; }
.detalhe-sol .meta { font-size: 12px; line-height: 1.8; color: #65776b; overflow-wrap: anywhere; }
.detalhe-sol hr { border: 0; border-top: 1px solid #e7ece9; margin: 14px 0; }
.detalhe-sol .rotulo { font-size: 12px; color: #6a7b71; }
.detalhe-sol .item { font-size: 17px; font-weight: 700; color: #1b3627; overflow-wrap: anywhere; }
.qtds { display: grid; grid-template-columns: 1fr 1fr; gap: 10px; margin-top: 14px; }
.qtds div { border: 1px solid #e1e8e3; border-radius: 8px; padding: 10px; }
.qtds small { font-size: 11px; color: #687b6e; display: block; }
.qtds strong { font-size: 15px; color: #1c3828; }
.detalhe-sol .nota-sol { font-size: 12px; line-height: 1.6; color: #5f7365; margin-top: 10px; overflow-wrap: anywhere; }
.detalhe-sol .nota-sol b { color: #294535; }
.detalhe-sol img { max-width: 150px; border-radius: 8px; margin-top: 10px; display: block; }
.detalhe-sol textarea { min-height: 80px; }
.resumo-devolucao { display: grid; grid-template-columns: repeat(3, minmax(0, 1fr)); gap: 12px; margin: 6px 0 16px; }
.resumo-devolucao div { background: #f3f6f4; border: 1px solid #e1e8e3; border-radius: 10px; padding: 12px 16px; }
.resumo-devolucao small { display: block; font-size: 12px; color: #63766a; }
.resumo-devolucao b { display: block; font-size: 24px; color: #1c3828; }
.resumo-devolucao .destaque { background: var(--verde-claro); border-color: #cfe3d6; }
.resumo-devolucao .destaque b, .resumo-devolucao .destaque small { color: var(--verde); }

/* ---------- Relatórios ---------- */
.kpis-escuros { display: grid; grid-template-columns: repeat(4, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }
.kpis-escuros.dois { grid-template-columns: repeat(2, minmax(0, 1fr)); }
.kpi-escuro { background: #0F3D1E; border-radius: 12px; padding: 20px; text-align: center; }
.kpi-escuro span { display: block; font-size: 12px; font-weight: 600; text-transform: uppercase; letter-spacing: .5px; color: #fff; }
.kpi-escuro strong { display: block; font-size: 26px; color: #fff; margin-top: 8px; }
.kpi-escuro .valores { display: flex; justify-content: center; gap: 32px; margin-top: 10px; }
.kpi-escuro .valores b { display: block; font-size: 22px; color: #fff; }
.kpi-escuro .valores b.limao { color: #C7E36B; }
.kpi-escuro .valores small { font-size: 11px; color: #e8f0d8; }
.graficos { display: grid; grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 14px; margin-bottom: 18px; }
.grafico { background: #0F3D1E; border-radius: 12px; padding: 18px 20px; color: #e8f0d8; }
.grafico h3 { margin: 0 0 14px; font-size: 14px; color: #C7E36B; text-transform: uppercase; }
.barra { display: grid; grid-template-columns: minmax(80px, 150px) minmax(0, 1fr) 46px; gap: 10px; align-items: center; font-size: 13px; margin: 9px 0; }
.barra span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.barra i { display: block; height: 16px; background: #9ACD32; border-radius: 4px; min-width: 3px; }
.grafico.coord .barra i { background: #7FB069; }
.barra b { text-align: right; }

@media (max-width: 1100px) {
  .area-solicitacoes { grid-template-columns: 1fr; }
  .detalhe-sol { position: static; }
  .kpis-escuros { grid-template-columns: repeat(2, minmax(0, 1fr)); }
}
@media (max-width: 900px) {
  .mini-indicadores { grid-template-columns: repeat(2, minmax(0, 1fr)); }
  .graficos { grid-template-columns: 1fr; }
}
@media (max-width: 640px) {
  .grade, .grade.tres, .linha-add, .barra-catalogo { grid-template-columns: 1fr; }
  .mini-indicadores, .mini-indicadores.tres, .resumo-devolucao { grid-template-columns: 1fr; }
  .lista-sol .cab, .linha-sol { grid-template-columns: minmax(0, 1.4fr) minmax(0, 1.2fr) 96px; }
  .rolar-sol { max-height: 420px; }
  .linha-sol .quem small { display: none; }
  .lista-sol .cab span:nth-child(4), .linha-sol > span:nth-child(4) { display: none; }
  .kpis-escuros, .kpis-escuros.dois { grid-template-columns: 1fr; }
  .grade-cartoes { grid-template-columns: repeat(2, minmax(0, 1fr)); gap: 10px; }
  .cartao-item .foto { height: 120px; }
  .pendencias th:nth-child(3), .pendencias td:nth-child(3) { display: none; }
}
"""


# =============================================================================
# TELAS (templates HTML). O Jinja preenche os {{ }} com os dados.
# =============================================================================
TEMPLATES = {}

# ---------- Base de todas as páginas ----------
TEMPLATES["base.html"] = r"""<!doctype html>
<html lang="pt-BR">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>{% if titulo %}{{ titulo }} · {% endif %}SIGAL · NGI Carajás</title>
<link rel="icon" href="{{ url_for('static', filename='favicon.png') }}">
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link rel="stylesheet" href="https://fonts.googleapis.com/css2?family=Manrope:wght@400;500;600;700;800&display=swap">
<link rel="stylesheet" href="{{ url_for('estilo', v=versao_estilo) }}">
</head>
<body>
{% block corpo %}{% endblock %}
<script src="{{ url_for('script', v=versao_estilo) }}"></script>
{% block scripts %}{% endblock %}
</body>
</html>"""

# ---------- Avisos (mensagens depois de salvar, erros...) ----------
TEMPLATES["avisos.html"] = r"""{% with mensagens = get_flashed_messages(with_categories=true) %}{% if mensagens %}
<div class="avisos">
{% for categoria, mensagem in mensagens %}
  {% set icones = {'sucesso': 'check_circle', 'erro': 'error', 'aviso': 'warning', 'info': 'info'} %}
  <div class="aviso {{ categoria if categoria in icones else 'info' }}" role="alert">
    {{ icone(icones.get(categoria, 'info')) }}<div>{{ mensagem }}</div>
  </div>
{% endfor %}
</div>
{% endif %}{% endwith %}"""

# ---------- Layout interno: menu lateral + conteúdo ----------
TEMPLATES["layout.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<header class="barra-topo">
  <button type="button" onclick="document.body.classList.toggle('menu-aberto')" aria-label="Abrir menu">{{ icone('menu') }}</button>
  <strong>NGI Carajás</strong>
</header>
<div class="fundo-menu" onclick="document.body.classList.remove('menu-aberto')"></div>
<div class="app">
  <aside class="menu-lateral">
    <div class="perfil">
      <div class="avatar">{{ iniciais }}</div>
      <div><div class="perfil-nome">{{ usuario.nome }}</div><div class="perfil-cargo">{{ usuario.perfil }}</div></div>
    </div>
    <div class="marca">
      <div class="marca-icone">◈</div>
      <div><div class="marca-nome">NGI Carajás</div><div class="marca-sub">Gestão de Almoxarifado</div></div>
    </div>
    <nav class="menu">
      {% for texto, rota, desenho in menu_itens %}
        <a href="{{ url_for(rota) }}" class="{{ 'ativo' if request.endpoint == rota }}">
          {{ icone(desenho) }}{{ texto }}
          {% if rota == 'solicitacoes' and total_pendentes %}<span class="badge">{{ total_pendentes }}</span>{% endif %}
        </a>
      {% endfor %}
      {% if menu_cadastros %}
        {% set cad_aberto = request.endpoint in menu_cadastros|map(attribute=1)|list %}
        <details {{ 'open' if cad_aberto }}>
          <summary>{{ icone('format_list_bulleted') }}Cadastros{{ icone('expand_more', 'seta') }}</summary>
          <div class="submenu">
            {% for texto, rota in menu_cadastros %}
              <a href="{{ url_for(rota) }}" class="{{ 'ativo' if request.endpoint == rota }}">{{ texto }}</a>
            {% endfor %}
          </div>
        </details>
      {% endif %}
      <div class="menu-separador"></div>
      <a href="{{ url_for('sair') }}">{{ icone('logout') }}Sair</a>
    </nav>
  </aside>
  <main class="conteudo">
    <div class="trilha">NGI Carajás &nbsp;/&nbsp; {{ titulo }}</div>
    {% include "avisos.html" %}
    {% block conteudo %}{% endblock %}
  </main>
</div>
{% endblock %}"""

# ---------- Login ----------
TEMPLATES["login.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<div class="acesso">
  <section class="acesso-foto" style="background-image:linear-gradient(180deg,rgba(5,31,24,.08) 15%,rgba(5,31,24,.4) 65%,rgba(5,31,24,.76)),url({{ url_for('static', filename='login_floresta.webp') }})">
    <div class="acesso-marca"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.4"><path d="M20 3C6 1 2 8 5 16c8 4 17-1 15-13ZM3 21 17 7"/></svg>NGI Carajás</div>
    <div class="acesso-mensagem">
      <div class="acesso-sobre">GESTÃO DE ALMOXARIFADO</div>
      <h1>Organização que <br>apoia a <br>conservação.</h1>
      <p>Materiais, pessoas e recursos conectados ao cuidado com a natureza.</p>
      <div class="acesso-traco"></div>
    </div>
    <div class="acesso-legenda">Núcleo de Gestão Integrada de Carajás</div>
    <span class="acesso-credito">Foto: João Marcos Rosa</span>
  </section>
  <section class="acesso-painel">
    <div class="acesso-caixa">
      <div class="acesso-titulo">
        <img src="{{ url_for('static', filename='logo_icmbio.webp') }}" alt="ICMBio — Instituto Chico Mendes de Conservação da Biodiversidade">
        <h2>Bem-vindo de volta ao <span>SIGAL</span></h2>
        <p>Sistema de Gestão de Almoxarifado do NGI Carajás</p>
      </div>
      {% include "avisos.html" %}
      <form method="post" class="campos">
        <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
        <input type="hidden" name="proximo" value="{{ proximo }}">
        <div class="campo"><label for="usuario">Usuário / E-mail</label>
          <input id="usuario" name="usuario" type="email" autocomplete="username" value="{{ email_digitado }}" required autofocus></div>
        <div class="campo"><label for="senha">Senha</label>
          <input id="senha" name="senha" type="password" autocomplete="current-password" required></div>
        <button class="botao primario largo" type="submit" style="margin-top:10px">Entrar no Sistema</button>
      </form>
      <div class="acesso-esqueci"><a class="botao link" href="{{ url_for('esqueci_senha') }}">Esqueci a senha</a></div>
      <p class="acesso-restrito"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8"><rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V6a4 4 0 0 1 8 0v4m-4 4v3"/></svg>Acesso restrito a usuários cadastrados</p>
      <p class="acesso-rodape">ICMBio · NGI Carajás</p>
      <img class="acesso-logos" src="{{ url_for('static', filename='logos_unidades.webp') }}" alt="Logos das unidades de conservação do NGI Carajás: Campos Ferruginosos, Carajás, Tapirapé-Aquiri, Igarapé Gelado, Itacaiúnas e Tapirapé">
    </div>
  </section>
</div>
{% endblock %}"""

# ---------- Esqueci a senha ----------
TEMPLATES["esqueci_senha.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<div class="acesso-simples">
  <img class="logo" src="{{ url_for('static', filename='logo_icmbio.webp') }}" alt="ICMBio">
  <div class="cartao">
    <h2>{{ icone('key') }}Recuperar acesso</h2>
    <p class="sub">Informe o seu e-mail. Enviaremos um link para você criar uma nova senha.</p>
    {% include "avisos.html" %}
    <form method="post" class="campos">
      <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
      <div class="campo"><label for="email">E-mail corporativo</label>
        <input id="email" name="email" type="email" placeholder="exemplo@icmbio.gov.br" required autofocus></div>
      <button class="botao primario largo" type="submit">Enviar instruções</button>
      <a class="botao largo" href="{{ url_for('login') }}">Voltar para o login</a>
    </form>
  </div>
</div>
{% endblock %}"""

# ---------- Criar nova senha pelo link do e-mail ----------
TEMPLATES["redefinir_senha.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<div class="acesso-simples">
  <img class="logo" src="{{ url_for('static', filename='logo_icmbio.webp') }}" alt="ICMBio">
  <div class="cartao">
    <h2>{{ icone('lock') }}Criar nova senha</h2>
    {% if problema %}
      <div class="avisos"><div class="aviso erro">{{ icone('error') }}<div>{{ problema }}</div></div></div>
      <a class="botao primario largo" href="{{ url_for('esqueci_senha') }}">Solicitar novo link</a>
    {% else %}
      <p class="sub">Definindo nova senha para <strong>{{ email }}</strong></p>
      {% include "avisos.html" %}
      <form method="post" class="campos">
        <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
        <div class="campo"><label for="senha">Nova senha</label><input id="senha" name="senha" type="password" autocomplete="new-password" required autofocus></div>
        <div class="campo"><label for="confirmacao">Confirmar nova senha</label><input id="confirmacao" name="confirmacao" type="password" autocomplete="new-password" required></div>
        <button class="botao primario largo" type="submit">Salvar nova senha</button>
      </form>
    {% endif %}
  </div>
</div>
{% endblock %}"""

# ---------- Troca obrigatória (senha fraca) ----------
TEMPLATES["trocar_senha.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<div class="acesso-simples">
  <div class="cartao">
    <h2>{{ icone('lock') }}Crie uma nova senha</h2>
    <p class="sub">Olá, {{ usuario.nome }}. Sua senha atual é muito fácil de adivinhar. Para proteger o sistema,
      crie uma senha nova com pelo menos 6 caracteres antes de continuar.</p>
    {% include "avisos.html" %}
    <form method="post" class="campos">
      <input type="hidden" name="_csrf" value="{{ csrf_token() }}">
      <div class="campo"><label for="senha">Nova senha</label><input id="senha" name="senha" type="password" autocomplete="new-password" required autofocus></div>
      <div class="campo"><label for="confirmacao">Confirmar nova senha</label><input id="confirmacao" name="confirmacao" type="password" autocomplete="new-password" required></div>
      <button class="botao primario largo" type="submit">Salvar e continuar</button>
      <a class="botao largo" href="{{ url_for('sair') }}">Sair do sistema</a>
    </form>
  </div>
</div>
{% endblock %}"""

# ---------- Painel Geral ----------
TEMPLATES["painel.html"] = r"""{% extends "layout.html" %}
{% block conteudo %}
<div class="cabecalho">
  <h1>Painel geral de controle</h1>
  <p>Visão geral do estoque e das movimentações do almoxarifado</p>
</div>

<div class="indicadores">
  <div class="indicador">
    <div class="indicador-icone" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m12 3 9 5v9l-9 5-9-5V8l9-5Z"/><path d="m3 8 9 5 9-5M12 13v9M7.5 5.5l9 5"/></svg></div>
    <div><div class="indicador-rotulo">Itens cadastrados</div><div class="indicador-valor">{{ indicadores.itens|numero }}</div></div>
  </div>
  {% set alerta = 'alerta' if indicadores.esgotados > 0 else '' %}
  <a class="indicador clicavel {{ 'ativo' if filtro == 'esgotados' }}" id="ver-esgotados" href="{{ url_for('painel', filtro='esgotados') }}#tabela-estoque" title="Ver os produtos sem estoque">
    <div class="indicador-icone {{ alerta }}" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m10.3 4-8 14a2 2 0 0 0 1.7 3h16a2 2 0 0 0 1.7-3l-8-14a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 4h.01"/></svg></div>
    <div><div class="indicador-rotulo">Produtos esgotados</div><div class="indicador-valor {{ alerta }}">{{ indicadores.esgotados|numero }}</div>
      {% if indicadores.esgotados %}<div class="indicador-link">Ver itens {{ icone('chevron_right') }}</div>{% endif %}</div>
  </a>
  <div class="indicador">
    <div class="indicador-icone mov" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M7 20V4m-5 5 5-5 5 5M17 4v16m-5-5 5 5 5-5"/></svg></div>
    <div><div class="indicador-rotulo">Movimentações realizadas</div><div class="indicador-valor">{{ indicadores.movimentacoes|numero }}</div></div>
  </div>
</div>

<section class="cartao">
  <div class="cartao-titulo"><h2>Controle de estoque</h2><p>Consulte os materiais cadastrados</p></div>
  <div class="filtro-ativo" id="filtro-esgotados" {{ 'hidden' if filtro != 'esgotados' }}>{{ icone('warning') }}<span>Mostrando só os <b>produtos esgotados</b> (saldo zero).</span>
    <a href="{{ url_for('painel') }}" id="limpar-esgotados">Mostrar todos</a></div>
  <div class="campos duas" style="margin-bottom:16px">
    <div class="campo"><label for="busca">Buscar por nome do material ou código</label>
      <input id="busca" type="search" placeholder="Digite o termo para pesquisar..." autocomplete="off"></div>
    <div class="campo"><label for="categoria">Filtrar por categoria</label>
      <select id="categoria"><option value="">Todas</option>{% for c in categorias %}<option>{{ c }}</option>{% endfor %}</select></div>
  </div>
  <div class="tabela-caixa">
    <table class="tabela" id="tabela-estoque">
      <thead><tr>
        <th data-tipo="texto">Código</th>
        <th data-tipo="texto">Item</th>
        <th data-tipo="num" class="num">Quantidade</th>
        <th data-tipo="texto" class="some-celular">Categoria</th>
        <th data-tipo="num" class="num some-celular">Valor unitário</th>
        <th data-tipo="num" class="num">Valor total</th>
      </tr></thead>
      <tbody>
      {% for p in produtos %}
        <tr class="{{ 'zerado' if p.quantidade|int == 0 }}" data-zerado="{{ '1' if p.quantidade|int == 0 else '0' }}" data-busca="{{ (p.codigo ~ ' ' ~ p.item)|lower }}" data-categoria="{{ p.categoria or '' }}">
          <td class="codigo" data-valor="{{ p.codigo }}">{{ p.codigo }}</td>
          <td data-valor="{{ p.item }}">{{ p.item }}</td>
          <td class="num" data-valor="{{ p.quantidade }}">{{ p.quantidade|numero }}</td>
          <td class="some-celular" data-valor="{{ p.categoria or '' }}">{{ p.categoria or '-' }}</td>
          <td class="num some-celular" data-valor="{{ p.valor_unitario }}">{{ p.valor_unitario|moeda }}</td>
          <td class="num" data-valor="{{ p.valor_total }}">{{ p.valor_total|moeda }}</td>
        </tr>
      {% endfor %}
      </tbody>
    </table>
    <div class="vazio" id="sem-resultado" {% if produtos %}hidden{% endif %}>Nenhum material encontrado com os filtros aplicados.</div>
  </div>
  <div class="tabela-rodape">
    <span id="contador">{{ produtos|length }} materiais</span>
    <span class="legenda-zerado"><i></i>Em vermelho: sem estoque</span>
  </div>
</section>
{% endblock %}
{% block scripts %}
<script>
// Busca e filtro acontecem no próprio navegador: resposta instantânea.
(function () {
  const busca = document.getElementById('busca'), categoria = document.getElementById('categoria');
  const corpo = document.querySelector('#tabela-estoque tbody'), linhas = Array.from(corpo.rows);
  const contador = document.getElementById('contador'), semResultado = document.getElementById('sem-resultado');
  const cartao = document.getElementById('ver-esgotados'), aviso = document.getElementById('filtro-esgotados');
  let soEsgotados = !aviso.hidden;
  function semAcento(t) { return t.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase(); }
  linhas.forEach(l => l.dataset.buscaLimpa = semAcento(l.dataset.busca));
  function filtrar() {
    const termo = semAcento(busca.value.trim()), cat = categoria.value;
    let visiveis = 0;
    linhas.forEach(l => {
      const ok = (!termo || l.dataset.buscaLimpa.includes(termo)) && (!cat || l.dataset.categoria === cat) && (!soEsgotados || l.dataset.zerado === '1');
      l.hidden = !ok; if (ok) visiveis++;
    });
    contador.textContent = visiveis + (visiveis === 1 ? ' material' : ' materiais');
    semResultado.hidden = visiveis > 0;
  }
  busca.addEventListener('input', filtrar);
  categoria.addEventListener('change', filtrar);
  // Cartão "Produtos esgotados": liga/desliga o filtro sem recarregar a página.
  function esgotados(ligar) {
    soEsgotados = ligar; aviso.hidden = !ligar; cartao.classList.toggle('ativo', ligar);
    history.replaceState(null, '', ligar ? cartao.href.split('#')[0] : document.getElementById('limpar-esgotados').href);
    filtrar();
  }
  cartao.addEventListener('click', e => {
    e.preventDefault(); esgotados(!soEsgotados);
    if (soEsgotados) document.querySelector('#tabela-estoque').closest('.cartao').scrollIntoView({ behavior: 'smooth', block: 'start' });
  });
  document.getElementById('limpar-esgotados').addEventListener('click', e => { e.preventDefault(); esgotados(false); });
  if (soEsgotados) filtrar();
  // Clique no título da coluna ordena (clique de novo inverte).
  document.querySelectorAll('#tabela-estoque th').forEach((th, i) => {
    th.addEventListener('click', () => {
      const num = th.dataset.tipo === 'num', subir = th.dataset.ordem !== 'asc';
      document.querySelectorAll('#tabela-estoque th').forEach(o => { o.dataset.ordem = ''; });
      th.dataset.ordem = subir ? 'asc' : 'desc';
      linhas.sort((a, b) => {
        const x = a.cells[i].dataset.valor, y = b.cells[i].dataset.valor;
        const r = num ? parseFloat(x) - parseFloat(y) : x.localeCompare(y, 'pt-BR', { numeric: true });
        return subir ? r : -r;
      }).forEach(l => corpo.appendChild(l));
    });
  });
})();
</script>
{% endblock %}"""

# ---------- Erros ----------
TEMPLATES["erro.html"] = r"""{% extends "base.html" %}
{% block corpo %}
<div class="acesso-simples" style="text-align:center">
  <div class="cartao em-breve">
    <div class="selo erro">{{ icone('error') }}</div>
    <h2>{{ titulo }}</h2>
    <p>{{ mensagem }}</p>
    <a class="botao primario" href="{{ url_for('inicio') }}">Voltar ao início</a>
  </div>
</div>
{% endblock %}"""

# ---------- Peças reaproveitadas pelas telas (macros) ----------
TEMPLATES["componentes.html"] = r"""
{% macro csrf() %}<input type="hidden" name="_csrf" value="{{ csrf_token() }}">{% endmacro %}

{% macro cabecalho(titulo, subtitulo) %}<div class="cabecalho"><h1>{{ titulo }}</h1><p>{{ subtitulo }}</p></div>{% endmacro %}

{% macro abas(lista, atual, rota) %}<nav class="abas">{% for chave, texto, desenho in lista %}<a href="{{ url_for(rota, aba=chave) }}" class="{{ 'ativa' if chave == atual }}">{{ icone(desenho) }}<span>{{ texto }}</span></a>{% endfor %}</nav>{% endmacro %}

{% macro abas_pedido(ver, url_pedido, url_estoque) %}<nav class="abas"><a href="{{ url_pedido }}" data-painel-alvo="pedido" class="{{ 'ativa' if ver != 'estoque' }}">{{ icone('cart') }}<span>Fazer pedido</span></a><a href="{{ url_estoque }}" data-painel-alvo="estoque" class="{{ 'ativa' if ver == 'estoque' }}">{{ icone('inventory_2') }}<span>Consultar estoque</span></a></nav>{% endmacro %}

{% macro passo(numero, texto, detalhe='') %}<div class="passo"><b>{{ numero }}</b>{{ texto }}{% if detalhe %} <small>· {{ detalhe }}</small>{% endif %}</div>{% endmacro %}

{% macro aviso_info(texto) %}<div class="avisos"><div class="aviso info">{{ icone('info') }}<div>{{ texto }}</div></div></div>{% endmacro %}

{% macro selo(valor) %}{% set mapa = {
  'PENDENTE': ('Pendente', 'pendente'), 'APROVADA': ('Aprovada', 'ok'), 'REJEITADA': ('Rejeitada', 'ruim'),
  'CANCELADA': ('Cancelada', 'neutro'), 'EMPRESTADO': ('Emprestado', 'pendente'), 'DEVOLVIDO': ('Devolvido', 'ok'),
  'Entrada': ('Entrada', 'ok'), 'Saída': ('Saída', 'info'), 'Devolução': ('Devolução', 'roxo')} %}
{% set texto, classe = mapa.get(valor, (valor or '-', '')) %}<span class="selo-status {{ classe }}">{{ texto }}</span>{% endmacro %}

{% macro celula(v, c) %}{% set vazio = v is none or v == '' %}
{% if c.tipo == 'num' %}<td class="num {{ c.classe }}" data-valor="{{ '' if vazio else v }}">{{ '-' if vazio else v|numero }}</td>
{% elif c.tipo == 'id' %}<td class="{{ c.classe }}" data-valor="{{ v }}">{{ v }}</td>
{% elif c.tipo == 'moeda' %}<td class="num {{ c.classe }}" data-valor="{{ v or 0 }}">{{ v|moeda }}</td>
{% elif c.tipo == 'data' %}<td class="{{ c.classe }}" data-valor="{{ v|data_iso }}">{{ v|data_br }}</td>
{% elif c.tipo == 'status' %}<td class="{{ c.classe }}" data-valor="{{ v or '' }}">{{ selo(v) }}</td>
{% elif c.tipo == 'codigo' %}<td class="codigo {{ c.classe }}" data-valor="{{ v or '' }}">{{ '-' if vazio else v }}</td>
{% else %}<td class="{{ c.classe }}" data-valor="{{ '' if vazio else v }}">{{ '-' if vazio else v }}</td>{% endif %}
{% endmacro %}

{% macro tabela(id, colunas, linhas, vazio='Nenhum registro encontrado.', rotulo='registro', rotulo_plural='registros') %}
<div class="tabela-caixa"><table class="tabela ordenavel" id="{{ id }}" data-rotulo="{{ rotulo }}" data-rotulo-plural="{{ rotulo_plural }}">
<thead><tr>{% for c in colunas %}<th data-tipo="{{ 'num' if c.tipo in ('num', 'moeda', 'id') else 'texto' }}" class="{{ 'num' if c.tipo in ('num', 'moeda') }} {{ c.classe }}">{{ c.rotulo }}</th>{% endfor %}</tr></thead>
<tbody>{% for l in linhas %}<tr class="{{ l._classe or '' }}" data-busca="{{ l._busca or '' }}"{% for k, v in (l._dados or {}).items() %} data-{{ k }}="{{ v }}"{% endfor %}>{% for c in colunas %}{{ celula(l[c.campo], c) }}{% endfor %}</tr>{% endfor %}</tbody>
</table><div class="vazio" {% if linhas %}hidden{% endif %}>{{ vazio }}</div></div>
<div class="tabela-rodape"><span data-contador="{{ id }}">{{ linhas|length }} {{ rotulo if linhas|length == 1 else rotulo_plural }}</span>{{ caller() if caller }}</div>
{% endmacro %}

{% macro busca(alvo, rotulo='Buscar por nome ou código', placeholder='Digite para pesquisar...') %}
<div class="campo"><label>{{ rotulo }}</label><input type="search" data-busca-tabela="{{ alvo }}" placeholder="{{ placeholder }}" autocomplete="off"></div>
{% endmacro %}

{% macro filtro(alvo, campo, rotulo, opcoes, todos='Todas') %}
<div class="campo"><label>{{ rotulo }}</label><select data-filtro-tabela="{{ alvo }}" data-filtro-campo="{{ campo }}"><option value="">{{ todos }}</option>{% for o in opcoes %}<option>{{ o }}</option>{% endfor %}</select></div>
{% endmacro %}

{% macro opcoes_produtos(produtos, nome='item', selecionado=None) %}{% for p in produtos %}<option value="{{ p.codigo }}" {{ 'selected' if p.codigo == selecionado }}>{{ p.codigo }} - {{ p[nome] }} (Saldo: {{ p.quantidade }})</option>{% endfor %}{% endmacro %}

{% macro opcoes_coordenacao(coordenacoes, atual='') %}{% for c in coordenacoes %}<option {{ 'selected' if c == atual }}>{{ c }}</option>{% endfor %}{% endmacro %}

{% macro form_entrada(produtos, aba, nome='item') %}
<section class="cartao"><div class="cartao-titulo"><h2>Registro de entrada</h2><p>Some ao saldo o que chegou ao estoque.</p></div>
{% if not produtos %}{{ aviso_info('Nenhum material cadastrado para movimentar.') }}{% else %}
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="entrada"><input type="hidden" name="aba" value="{{ aba }}">
<div class="grade">
  <div class="campo"><label>Data da movimentação</label><input type="date" name="data" value="{{ retorno('data', hoje_iso()) }}" required></div>
  <div class="campo"><label>Material</label><select name="codigo">{{ opcoes_produtos(produtos, nome, retorno('codigo')) }}</select></div>
  <div class="campo"><label>Quantidade</label><input type="number" name="quantidade" min="1" value="{{ retorno('quantidade', 1) }}" required></div>
</div>
<div class="acoes-form"><button class="botao primario" type="submit">{{ icone('entrada') }}Registrar entrada</button></div>
</form>{% endif %}</section>
{% endmacro %}

{% macro form_saida(produtos, coordenacoes, aba, nome='item') %}
<section class="cartao"><div class="cartao-titulo"><h2>Registro de saída</h2><p>Baixe do saldo o que foi retirado.</p></div>
{% if not produtos %}{{ aviso_info('Nenhum material cadastrado para movimentar.') }}{% else %}
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="saida"><input type="hidden" name="aba" value="{{ aba }}">
<div class="grade">
  <div class="campo"><label>Data da movimentação</label><input type="date" name="data" value="{{ retorno('data', hoje_iso()) }}" required></div>
  <div class="campo"><label>Material</label><select name="codigo">{{ opcoes_produtos(produtos, nome, retorno('codigo')) }}</select></div>
  <div class="campo"><label>Quantidade</label><input type="number" name="quantidade" min="1" value="{{ retorno('quantidade', 1) }}" required></div>
  <div class="campo"><label>Pessoa responsável pela retirada</label><input name="responsavel" value="{{ retorno('responsavel') }}" required></div>
  <div class="campo"><label>Coordenação destino</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao')) }}</select></div>
</div>
<div class="acoes-form"><button class="botao primario" type="submit">{{ icone('saida') }}Registrar saída</button></div>
</form>{% endif %}</section>
{% endmacro %}

{% macro carrinho(titulo, subtitulo, itens, chave, nome, maximo, formato='saldo', codigo='', aba='', passos=3, texto_final='Informe a coordenação e envie', url_livres='', rotulo_item='Material') %}
<form method="post" class="cartao carrinho" data-inicial="{{ retorno('itens', '[]') }}" data-com-codigo="{{ '1' if codigo else '0' }}"{% if url_livres %} data-livres-url="{{ url_livres }}"{% endif %}>
  {{ csrf() }}<input type="hidden" name="acao" value="solicitar"><input type="hidden" name="aba" value="{{ aba }}"><input type="hidden" name="itens" class="carr-json">
  <div class="cartao-titulo"><h2>{{ titulo }}</h2><p>{{ subtitulo }}</p></div>
  {% set inicio = 2 if passos == 4 else 1 %}
  {% if passos == 4 %}{{ caller('antes') }}{% endif %}
  <div class="passo"><b>{{ inicio }}</b>Escolha o item e clique em "Adicionar ao carrinho" <small class="carr-periodo"></small></div>
  <div class="aviso aviso carr-periodo-invalido" hidden>{{ icone('warning') }}<div>A Data de Devolução não pode ser anterior à Data de Retirada. Ajuste o período.</div></div>
  <div class="campo carr-campo-busca"><label>Buscar {{ rotulo_item|lower }}</label><input type="search" class="carr-busca" placeholder="Digite o nome ou o código para encontrar..." autocomplete="off"></div>
  <p class="nota carr-sem-resultado" hidden>Nenhum item encontrado com essa busca.</p>
  <div class="linha-add">
    <div class="campo"><label>{{ rotulo_item }}</label><select class="carr-item">
      {% for i in itens %}{% set m = i[maximo]|int %}<option value="{{ i[chave] }}" data-max="{{ m }}" data-nome="{{ i[nome] }}" data-codigo="{{ i[codigo] if codigo else '' }}" {{ 'disabled' if m <= 0 }}>{% if formato == 'saldo' %}{{ i[codigo] }} - {{ i[nome] }} (Saldo: {{ m }}){% elif formato == 'periodo' %}{{ i[nome] }} (Disponível no período: {{ m }}){% else %}{{ i[nome] }} (Disponível: {{ m }}){% endif %}</option>{% endfor %}
    </select></div>
    <div class="campo"><label>Quantidade</label><input type="number" class="carr-qtd" min="1" value="1"></div>
    <button type="button" class="botao suave carr-add">{{ icone('cart') }}Adicionar ao carrinho</button>
  </div>
  <div class="passo"><b>{{ inicio + 1 }}</b>Confira o carrinho <small class="carr-contagem">· 0 itens</small></div>
  <div class="carr-lista"></div>
  <div class="passo"><b>{{ inicio + 2 }}</b>{{ texto_final }}</div>
  {{ caller('fim') }}
  <button type="submit" class="botao primario carr-enviar">{{ icone('send') }}<span>Enviar solicitação</span></button>
</form>
{% endmacro %}
"""

# ---------- Materiais disponíveis ----------
TEMPLATES["materiais.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, tabela, busca, filtro, carrinho, aviso_info, opcoes_coordenacao, abas_pedido %}
{% block conteudo %}
{{ cabecalho('Materiais Disponíveis no Almoxarifado', 'Consulte os itens em estoque e solicite a retirada de materiais') }}
{% if not produtos %}{{ aviso_info('Nenhum material disponível em estoque no momento.') }}{% else %}
{% set ver = 'estoque' if request.args.get('ver') == 'estoque' else 'pedido' %}
{{ abas_pedido(ver, url_for('materiais'), url_for('materiais', ver='estoque')) }}
<div data-painel="estoque" {{ 'hidden' if ver != 'estoque' }}>
<section class="cartao">
  <div class="cartao-titulo"><h2>Estoque disponível</h2><p>Saldo atual de cada material. Para pedir, use a aba "Fazer pedido".</p></div>
  <div class="grade filtros">{{ busca('tabela-materiais', 'Buscar por nome do material ou código') }}{{ filtro('tabela-materiais', 'categoria', 'Filtrar por categoria', categorias) }}</div>
  {{ tabela('tabela-materiais', [col('codigo', 'Código', 'codigo'), col('item', 'Item'), col('quantidade', 'Quantidade', 'num'), col('categoria', 'Categoria')], produtos, 'Nenhum material encontrado com os filtros aplicados.', 'material', 'materiais') }}
</section>
</div>
<div data-painel="pedido" {{ 'hidden' if ver == 'estoque' }}>
{% call(parte) carrinho('Nova solicitação', 'Siga os 3 passos. Todos os itens do carrinho seguem juntos em um único pedido.', produtos, 'codigo', 'item', 'quantidade', 'saldo', 'codigo') %}
  <div class="grade">
    <div class="campo"><label>Coordenação</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao', usuario.coordenacao)) }}</select></div>
    <div class="campo"><label>Observações (opcional)</label><input name="observacao" placeholder="Ex.: retirar na quinta pela manhã" value="{{ retorno('observacao') }}"></div>
  </div>
{% endcall %}
</div>
{% endif %}
{% endblock %}"""

# ---------- Brigada e Pesquisa ----------
TEMPLATES["setor.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, filtro, carrinho, aviso_info, csrf, form_entrada, form_saida, opcoes_coordenacao, abas_pedido %}
{% block conteudo %}
{{ cabecalho(cfg.titulo, cfg.subtitulo) }}
{% if usuario.admin %}{{ nav_abas(abas, aba, chave) }}{% endif %}
{% set colunas = [col('codigo', 'Código', 'codigo'), col('item', 'Item'), col('quantidade', 'Quantidade', 'num'), col('categoria', 'Categoria')] %}

{% if aba == 'itens' %}
<section class="cartao">
  <div class="cartao-titulo"><h2>Itens do {{ cfg.nome_estoque }}</h2><p>Todos os materiais cadastrados, com saldo e valor.</p></div>
  {% if not produtos %}{{ aviso_info('Nenhum material cadastrado no ' ~ cfg.nome_estoque ~ ' ainda.') }}{% else %}
  <div class="grade filtros">{{ busca('tabela-setor') }}</div>
  {{ tabela('tabela-setor', colunas + [col('valor_unitario', 'Valor unitário', 'moeda')], produtos, rotulo='material', rotulo_plural='materiais') }}
  {% endif %}
</section>

{% elif aba == 'solicitar' %}
{% if usuario.admin %}<p class="nota">Sua solicitação seguirá o fluxo normal de aprovação, como qualquer outra.</p>{% endif %}
{% if not disponiveis %}{{ aviso_info('Nenhum material disponível no ' ~ cfg.nome_estoque ~ ' no momento.') }}{% else %}
{% set ver = 'estoque' if (not usuario.admin and request.args.get('ver') == 'estoque') else 'pedido' %}
{% if not usuario.admin %}{{ abas_pedido(ver, url_for(request.endpoint), url_for(request.endpoint, ver='estoque')) }}{% endif %}
{% if not usuario.admin %}<div data-painel="estoque" {{ 'hidden' if ver != 'estoque' }}>
<section class="cartao">
  <div class="cartao-titulo"><h2>Materiais disponíveis</h2><p>Saldo atual de cada material. Para pedir, use a aba "Fazer pedido".</p></div>
  <div class="grade filtros">{{ busca('tabela-setor-disp', 'Buscar por nome do material ou código') }}</div>
  {{ tabela('tabela-setor-disp', colunas, disponiveis, rotulo='material', rotulo_plural='materiais') }}
</section>
</div>{% endif %}
<div data-painel="pedido" {{ 'hidden' if ver == 'estoque' }}>
{% call(parte) carrinho(cfg.titulo_pedido, 'Siga os 3 passos. Todos os itens do carrinho seguem juntos em um único pedido.', disponiveis, 'codigo', 'item', 'quantidade', 'saldo', 'codigo', aba, texto_final='Adicione uma observação, se precisar, e envie') %}
  <div class="campo"><label>Observações (opcional)</label><input name="observacao" placeholder="{{ cfg.exemplo_observacao }}" value="{{ retorno('observacao') }}"></div>
{% endcall %}
</div>
{% endif %}

{% elif aba == 'cadastrar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Cadastrar item</h2><p>Novo material no {{ cfg.nome_estoque }}.</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="{{ aba }}">
<div class="grade">
  <div class="campo"><label>Código</label><input name="codigo" value="{{ retorno('codigo') }}" required></div>
  <div class="campo"><label>Nome do material</label><input name="nome" value="{{ retorno('nome') }}" required></div>
  <div class="campo"><label>Categoria</label><select name="categoria">{% for c in categorias %}<option {{ 'selected' if c == retorno('categoria') }}>{{ c }}</option>{% else %}<option value="">Nenhuma categoria cadastrada</option>{% endfor %}</select></div>
  <div class="campo"><label>Valor unitário (R$)</label><input name="valor" inputmode="decimal" placeholder="0,00" value="{{ retorno('valor') }}"></div>
  <div class="campo"><label>Quantidade inicial</label><input type="number" name="quantidade" min="0" value="{{ retorno('quantidade', 0) }}"></div>
</div>
<div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Finalizar cadastro</button></div>
</form></section>

{% elif aba == 'categorias' %}
<div class="grade">
<section class="cartao"><div class="cartao-titulo"><h2>Categorias atuais</h2><p>Usadas para classificar os materiais deste estoque.</p></div>
  {% if not categorias %}{{ aviso_info('Nenhuma categoria cadastrada ainda.') }}{% else %}
  <div class="tabela-caixa"><table class="tabela"><tbody>{% for c in categorias %}<tr><td>{{ c }}</td><td class="num">
    <form method="post" style="display:inline">{{ csrf() }}<input type="hidden" name="aba" value="{{ aba }}"><input type="hidden" name="nome" value="{{ c }}">
    <button class="botao pequeno perigo" name="acao" value="categoria_excluir" data-confirmar="Excluir a categoria {{ c }}?">{{ icone('trash') }}Excluir</button></form>
  </td></tr>{% endfor %}</tbody></table></div>{% endif %}
</section>
<section class="cartao"><div class="cartao-titulo"><h2>Adicionar categoria</h2><p>{{ cfg.exemplo_categorias }}</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="categoria_adicionar"><input type="hidden" name="aba" value="{{ aba }}">
  <div class="campo"><label>Nova categoria</label><input name="nome" value="{{ retorno('nome') }}" required></div>
  <div class="acoes-form"><button class="botao suave" type="submit">{{ icone('plus') }}Adicionar categoria</button></div>
</form></section>
</div>

{% elif aba == 'entrada' %}{{ form_entrada(produtos, aba) }}
{% elif aba == 'saida' %}{{ form_saida(produtos, coordenacoes, aba) }}

{% elif aba == 'historico' %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico de movimentação</h2><p>Entradas, saídas e devoluções, das mais recentes para as mais antigas.</p></div>
  {% if not historico %}{{ aviso_info('Nenhuma movimentação registrada até o momento.') }}{% else %}
  <div class="grade filtros">{{ busca('tabela-hist', 'Buscar por material, pessoa ou coordenação') }}</div>
  {{ tabela('tabela-hist', colunas_historico, historico) }}{% endif %}
</section>

{% elif aba == 'editar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Editar ou excluir item</h2><p>Escolha o material para modificar.</p></div>
{% if not produtos %}{{ aviso_info('Nenhum material cadastrado no ' ~ cfg.nome_estoque ~ ' ainda.') }}{% else %}
  <div class="campo" style="margin-bottom:16px"><label>Material</label><select data-navegar="codigo">{% for p in produtos %}<option value="{{ p.codigo }}" {{ 'selected' if p.codigo == selecionado.codigo }}>{{ p.codigo }} - {{ p.item }}</option>{% endfor %}</select></div>
  <form method="post">{{ csrf() }}<input type="hidden" name="aba" value="{{ aba }}"><input type="hidden" name="codigo_original" value="{{ selecionado.codigo }}">
  <div class="grade">
    <div class="campo"><label>Código</label><input name="codigo" value="{{ selecionado.codigo }}" required></div>
    <div class="campo"><label>Nome</label><input name="nome" value="{{ selecionado.item }}" required></div>
    <div class="campo"><label>Quantidade (ajuste)</label><input type="number" name="quantidade" min="0" value="{{ selecionado.quantidade }}"></div>
    <div class="campo"><label>Categoria</label><select name="categoria">{% set lista = categorias if (not selecionado.categoria or selecionado.categoria in categorias) else [selecionado.categoria] + categorias %}{% for c in lista %}<option {{ 'selected' if c == selecionado.categoria }}>{{ c }}</option>{% else %}<option value="">Nenhuma categoria cadastrada</option>{% endfor %}</select></div>
    <div class="campo"><label>Valor unitário (R$)</label><input name="valor" inputmode="decimal" value="{{ '%.2f'|format(selecionado.valor_unitario|float)|replace('.', ',') }}"></div>
  </div>
  <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar alterações</button>
  <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir {{ selecionado.item }}? Esta ação não pode ser desfeita.">{{ icone('trash') }}Excluir produto</button></div>
  </form>
{% endif %}</section>
{% endif %}
{% endblock %}"""

# ---------- Livros e Produtos ----------
TEMPLATES["livros.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, carrinho, aviso_info, csrf, form_entrada, form_saida, opcoes_coordenacao %}
{% block conteudo %}
{{ cabecalho('Livros e Produtos', 'Catálogo de livros e livretos disponíveis, com foto de referência') }}
<div class="mini-indicadores tres">
  <div class="mini-indicador">{{ icone('menu_book') }}<div><strong>{{ indicadores.titulos|numero }}</strong><span>títulos cadastrados</span></div></div>
  <div class="mini-indicador">{{ icone('inventory_2') }}<div><strong>{{ indicadores.exemplares|numero }}</strong><span>exemplares disponíveis</span></div></div>
  <div class="mini-indicador alerta">{{ icone('warning') }}<div><strong>{{ indicadores.sem_estoque|numero }}</strong><span>títulos sem estoque</span></div></div>
</div>
{{ nav_abas(abas, aba, 'livros') }}

{% if aba == 'itens' %}
{% if not catalogo %}{{ aviso_info('Nenhum livro ou produto disponível no momento.') }}{% else %}
{% if not usuario.admin %}<p class="nota">Para pedir, abra a aba "Fazer solicitação (carrinho)".</p>{% endif %}
<div class="barra-catalogo"><div class="campo"><label>Buscar por título ou código</label><input type="search" data-busca-cartoes="cartoes-livros" placeholder="Digite para pesquisar..."></div></div>
<div class="grade-cartoes" id="cartoes-livros">
{% for l in catalogo %}
  <article class="cartao-item" data-busca="{{ l._busca }}">
    <div class="foto">{% if l.foto_url %}<img src="{{ l.foto_url }}" alt="Capa: {{ l.titulo }}" loading="lazy">{% else %}Sem foto{% endif %}
      {% if l.quantidade|int > 0 %}<span class="selo-status ok">Disponível</span>{% else %}<span class="selo-status ruim">Sem estoque</span>{% endif %}</div>
    <div class="nome" title="{{ l.titulo }}">{{ l.titulo }}</div>
    <div class="meta">Código: {{ l.codigo }} · {{ l.tipo or '-' }}</div>
    <div class="rodape-livro">Disponível: <strong style="color:{{ '#167543' if l.quantidade|int > 0 else '#ba3445' }}">{{ l.quantidade }}</strong></div>
  </article>
{% endfor %}
</div>
<div class="vazio" data-vazio-cartoes="cartoes-livros" hidden>Nenhum item encontrado.</div>
{% endif %}

{% elif aba == 'solicitar' %}
{% if usuario.admin %}<p class="nota">Sua solicitação seguirá o fluxo normal de aprovação, como qualquer outra.</p>{% endif %}
{% if not disponiveis %}{{ aviso_info('Nenhum livro ou produto disponível no momento.') }}{% else %}
{% call(parte) carrinho('Nova solicitação de livros/produtos', 'Siga os 3 passos. Todos os itens do carrinho seguem juntos em um único pedido.', disponiveis, 'codigo', 'titulo', 'quantidade', 'disponivel', '', aba, texto_final='Informe a coordenação, a justificativa e envie', rotulo_item='Item') %}
  <div class="grade">
    <div class="campo"><label>Coordenação *</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao', usuario.coordenacao)) }}</select></div>
    <div class="campo inteira"><label>Justificativa *</label><textarea name="justificativa" rows="3" placeholder="Explique o motivo da solicitação (ex: atividade de educação ambiental, distribuição em evento, etc.)">{{ retorno('justificativa') }}</textarea></div>
  </div>
{% endcall %}
{% endif %}

{% elif aba == 'cadastrar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Cadastrar item</h2><p>A foto de referência é obrigatória.</p></div>
<form method="post" enctype="multipart/form-data">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="{{ aba }}">
<div class="grade">
  <div class="campo"><label>Código</label><input name="codigo" value="{{ retorno('codigo') }}" required></div>
  <div class="campo"><label>Título do livro/livreto</label><input name="titulo" value="{{ retorno('titulo') }}" required></div>
  <div class="campo"><label>Tipo</label><select name="tipo"><option>Livro</option><option {{ 'selected' if retorno('tipo') == 'Livreto' }}>Livreto</option></select></div>
  <div class="campo"><label>Quantidade inicial</label><input type="number" name="quantidade" min="0" value="{{ retorno('quantidade', 0) }}"></div>
  <div class="campo inteira"><label>Foto de referência *</label><input type="file" name="foto" accept="image/png,image/jpeg" required><small class="ajuda">PNG ou JPEG, até 5 MB.</small></div>
</div>
<div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Finalizar cadastro</button></div>
</form></section>

{% elif aba == 'entrada' %}{{ form_entrada(todos, aba, 'titulo') }}
{% elif aba == 'saida' %}{{ form_saida(todos, coordenacoes, aba, 'titulo') }}

{% elif aba == 'historico' %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico de movimentação</h2><p>Entradas e saídas de livros e produtos.</p></div>
  {% if not historico %}{{ aviso_info('Nenhuma movimentação registrada até o momento.') }}{% else %}
  <div class="grade filtros">{{ busca('tabela-hist', 'Buscar por título, pessoa ou coordenação') }}</div>
  {{ tabela('tabela-hist', colunas_historico, historico) }}{% endif %}
</section>

{% elif aba == 'editar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Editar ou excluir item</h2><p>Escolha o livro ou produto para modificar.</p></div>
{% if not todos %}{{ aviso_info('Nenhum livro ou produto cadastrado ainda.') }}{% else %}
  <div class="campo" style="margin-bottom:16px"><label>Item</label><select data-navegar="codigo">{% for l in todos %}<option value="{{ l.codigo }}" {{ 'selected' if l.codigo == selecionado.codigo }}>{{ l.codigo }} - {{ l.titulo }}</option>{% endfor %}</select></div>
  {% if selecionado.foto_url %}<img src="{{ selecionado.foto_url }}" alt="Foto atual" style="max-width:180px;border-radius:8px;margin-bottom:14px">{% endif %}
  <form method="post" enctype="multipart/form-data">{{ csrf() }}<input type="hidden" name="aba" value="{{ aba }}"><input type="hidden" name="codigo_original" value="{{ selecionado.codigo }}">
  <div class="grade">
    <div class="campo"><label>Código</label><input name="codigo" value="{{ selecionado.codigo }}" required></div>
    <div class="campo"><label>Título</label><input name="titulo" value="{{ selecionado.titulo }}" required></div>
    <div class="campo"><label>Tipo</label><select name="tipo"><option>Livro</option><option {{ 'selected' if selecionado.tipo == 'Livreto' }}>Livreto</option></select></div>
    <div class="campo"><label>Quantidade (ajuste)</label><input type="number" name="quantidade" min="0" value="{{ selecionado.quantidade }}"></div>
    <div class="campo"><label>Substituir foto (opcional)</label><input type="file" name="foto" accept="image/png,image/jpeg"></div>
    <div class="campo" style="align-self:end"><label class="check"><input type="checkbox" name="remover_foto" value="1">Remover foto atual (ficar sem foto)</label></div>
  </div>
  <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar alterações</button>
  <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir {{ selecionado.titulo }}? Esta ação não pode ser desfeita.">{{ icone('trash') }}Excluir item</button></div>
  </form>
{% endif %}</section>
{% endif %}
{% endblock %}"""

# ---------- Movimentação de estoque ----------
TEMPLATES["movimentacao.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, filtro, aviso_info, csrf, form_entrada, form_saida, opcoes_coordenacao, opcoes_produtos, passo %}
{% block conteudo %}
{{ cabecalho('Movimentação de Estoque', 'Registre entradas, saídas e devoluções, e consulte o histórico de movimentações') }}
{{ nav_abas(abas, aba, 'movimentacao') }}
{% if aba == 'entrada' %}{{ form_entrada(produtos, aba) }}
{% elif aba == 'saida' %}{{ form_saida(produtos, coordenacoes, aba) }}
{% elif aba == 'historico' %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico de movimentação</h2><p>Entradas, saídas e devoluções do almoxarifado geral.</p></div>
  {% if not historico %}{{ aviso_info('Nenhuma movimentação registrada até o momento.') }}{% else %}
  <div class="grade filtros">{{ busca('tabela-hist', 'Buscar por material, pessoa ou coordenação') }}{{ filtro('tabela-hist', 'tipo', 'Tipo', ['Entrada', 'Saída', 'Devolução'], 'Todos') }}</div>
  {% for h in historico %}{% set _ = h.update({'_dados': {'tipo': h.tipo}}) %}{% endfor %}
  {{ tabela('tabela-hist', colunas_historico, historico, rotulo='movimentação', rotulo_plural='movimentações') }}{% endif %}
</section>
{% elif aba == 'devolucao' %}
<section class="cartao">
  <div class="cartao-titulo"><h2>Registrar devolução de sobra</h2><p>A quantidade volta para o estoque e fica registrada como "Devolução" no histórico.</p></div>
  <nav class="abas" style="margin-bottom:16px">
    <a href="{{ url_for('movimentacao', aba='devolucao') }}" class="{{ 'ativa' if modo != 'avulsa' }}">Com solicitação</a>
    <a href="{{ url_for('movimentacao', aba='devolucao', modo='avulsa') }}" class="{{ 'ativa' if modo == 'avulsa' }}">Sem solicitação (saída manual)</a>
  </nav>
  {% if modo != 'avulsa' %}
    {% if not aprovadas %}{{ aviso_info('Nenhuma solicitação de material aprovada com saldo a devolver.') }}{% else %}
    <form method="post" id="form-devolucao">{{ csrf() }}<input type="hidden" name="acao" value="devolucao_vinculada"><input type="hidden" name="aba" value="devolucao">
      {{ passo(1, 'Escolha a solicitação', 'digite o nº, o item ou o nome para buscar') }}
      <div class="campo"><input type="search" id="busca-devolucao" placeholder="Buscar por nº, item ou solicitante..." autocomplete="off" style="margin-bottom:8px">
      <select name="solicitacao" id="sol-devolucao" size="1">
        {% for s in aprovadas %}<option value="{{ s.id }}" data-item="{{ s.item_nome }}" data-pessoa="{{ s.solicitante_nome }}" data-coord="{{ s.coordenacao or '-' }}" data-quando="{{ s.quando }}" data-origem="{{ s.origem_rotulo }}" data-entregue="{{ s.quantidade }}" data-devolvida="{{ s.devolvida }}" data-restante="{{ s.restante }}" {{ 'selected' if retorno('solicitacao') == s.id|string }}>Nº {{ s.id }} · {{ s.item_nome }} · {{ s.solicitante_nome }} ({{ s.coordenacao or '-' }})</option>{% endfor %}
      </select></div>
      {{ passo(2, 'Confira e registre') }}
      <div class="subtitulo" id="dev-titulo"></div>
      <p class="nota" id="dev-meta"></p>
      <div class="resumo-devolucao"><div><small>Entregue</small><b id="dev-entregue">-</b></div><div><small>Já devolvido</small><b id="dev-devolvida">-</b></div><div class="destaque"><small>Pode devolver</small><b id="dev-restante">-</b></div></div>
      <div class="grade tres">
        <div class="campo"><label>Quantidade devolvida</label><input type="number" name="quantidade" id="dev-qtd" min="1" value="1" required></div>
        <div class="campo"><label>Quem está devolvendo</label><input name="quem" id="dev-quem" value="{{ retorno('quem') }}" required></div>
        <div class="campo"><label>Data da devolução</label><input type="date" name="data" value="{{ hoje.isoformat() }}" required></div>
      </div>
      <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('devolucao') }}Registrar devolução</button></div>
    </form>
    {% endif %}
  {% else %}
    <p class="nota">Para retiradas lançadas em "Registro de saída" do almoxarifado geral, sem pedido no sistema.</p>
    {% if not produtos %}{{ aviso_info('Nenhum produto cadastrado.') }}{% else %}
    <form method="post">{{ csrf() }}<input type="hidden" name="acao" value="devolucao_avulsa"><input type="hidden" name="aba" value="devolucao">
      <div class="grade">
        <div class="campo"><label>Material</label><select name="codigo">{{ opcoes_produtos(produtos, 'item', retorno('codigo')) }}</select></div>
        <div class="campo"><label>Quantidade devolvida</label><input type="number" name="quantidade" min="1" value="1" required></div>
        <div class="campo"><label>Quem está devolvendo</label><input name="quem" value="{{ retorno('quem') }}" required></div>
        <div class="campo"><label>Coordenação</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao')) }}</select></div>
        <div class="campo"><label>Data da devolução</label><input type="date" name="data" value="{{ hoje.isoformat() }}" required></div>
      </div>
      <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('devolucao') }}Registrar devolução</button></div>
    </form>
    {% endif %}
  {% endif %}
</section>
{% endif %}
{% endblock %}
{% block scripts %}
<script>
(function () {
  const sel = document.getElementById('sol-devolucao');
  if (!sel) return;
  const busca = document.getElementById('busca-devolucao'), qtd = document.getElementById('dev-qtd'), quem = document.getElementById('dev-quem');
  const opcoes = Array.from(sel.options);
  let quemEditado = !!quem.value;
  quem.addEventListener('input', () => { quemEditado = true; });
  function mostrar() {
    const o = sel.selectedOptions[0];
    if (!o) return;
    document.getElementById('dev-titulo').textContent = 'Nº ' + o.value + ' · ' + o.dataset.item + ' — ' + o.dataset.pessoa + ' (' + o.dataset.coord + ')';
    document.getElementById('dev-meta').textContent = 'Aprovado em ' + o.dataset.quando + ' · ' + o.dataset.origem;
    document.getElementById('dev-entregue').textContent = o.dataset.entregue;
    document.getElementById('dev-devolvida').textContent = o.dataset.devolvida;
    document.getElementById('dev-restante').textContent = o.dataset.restante;
    qtd.max = o.dataset.restante;
    if (+qtd.value > +o.dataset.restante) qtd.value = o.dataset.restante;
    if (!quemEditado) quem.value = o.dataset.pessoa;
  }
  busca.addEventListener('input', () => {
    const termo = semAcento(busca.value.trim());
    let primeira = null;
    opcoes.forEach(o => { const ok = !termo || semAcento(o.textContent).includes(termo); o.hidden = !ok; if (ok && !primeira) primeira = o; });
    if (sel.selectedOptions[0] && sel.selectedOptions[0].hidden && primeira) { primeira.selected = true; }
    mostrar();
  });
  sel.addEventListener('change', () => { quemEditado = false; mostrar(); });
  mostrar();
})();
</script>
{% endblock %}"""

# ---------- Empréstimo de material ----------
TEMPLATES["emprestimos.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, carrinho, aviso_info, csrf, opcoes_coordenacao, passo %}
{% macro catalogo(itens, admin) %}
<div class="barra-catalogo">
  <div class="campo"><label>Buscar por nome ou código</label><input type="search" data-busca-cartoes="cartoes-emp" data-busca-tabela="tabela-emp" placeholder="Digite o material ou o código..."></div>
  <div class="alternar-visao" data-alternar="cartoes-emp|caixa-tabela-emp"><button type="button" class="ativo" data-visao="cartoes-emp">Cartões</button><button type="button" data-visao="caixa-tabela-emp">Tabela</button></div>
</div>
<div class="grade-cartoes" id="cartoes-emp">
{% for i in itens %}
  <article class="cartao-item" data-busca="{{ i._busca }}">
    <div class="foto">{% if i.foto_url %}<img src="{{ i.foto_url }}" alt="{{ i.item }}" loading="lazy">{% else %}Sem foto{% endif %}
      {% if i.quantidade_disponivel|int > 0 %}<span class="selo-status ok">Disponível</span>{% else %}<span class="selo-status pendente">Em uso hoje</span>{% endif %}</div>
    <div class="nome" title="{{ i.item }}">{{ i.item }}</div>
    <div class="meta">{{ i.codigo or 'Sem código' }}</div>
    <div class="numeros"><div><span>Total</span><b>{{ i.quantidade_total }}</b></div><div><span>Disponíveis</span><b>{{ i.quantidade_disponivel }}</b></div><div><span>Emprestados</span><b>{{ i.emprestados }}</b></div></div>
    {% if admin %}
      <div class="acoes"><a class="botao pequeno suave" href="{{ url_for('emprestimos', aba='saida', item=i.id) }}">Registrar saída</a><a class="botao pequeno" href="{{ url_for('emprestimos', aba='itens', editar=i.id) }}#editar">Editar</a></div>
    {% else %}
      {% if i.quantidade_disponivel|int <= 0 and i.previsao %}<div class="obs">Devolução prevista: {{ i.previsao|data_br }}</div>{% endif %}
      <div class="obs">{{ i.observacao or 'Sem observações' }}</div>
    {% endif %}
  </article>
{% endfor %}
</div>
<div class="vazio" data-vazio-cartoes="cartoes-emp" hidden>Nenhum material encontrado.</div>
<div id="caixa-tabela-emp" hidden>{{ tabela('tabela-emp', [col('codigo', 'Código', 'codigo'), col('item', 'Item / equipamento'), col('quantidade_total', 'Qtd total', 'num'), col('quantidade_disponivel', 'Disponível hoje', 'num'), col('emprestados', 'Emprestados', 'num'), col('observacao', 'Observações')], itens, rotulo='material', rotulo_plural='materiais') }}</div>
{% endmacro %}
{% macro agenda_itens(itens, agenda) %}
<section class="cartao" id="agenda">
  <div class="cartao-titulo"><h2>Agenda dos itens</h2><p>Veja os dias em que o item já está reservado ou em uso antes de escolher o seu período.</p></div>
  <div class="campo" style="max-width:520px"><label>Item</label><select id="agenda-item">{% for i in itens %}<option value="{{ i.id }}">{{ i.item }} (total no acervo: {{ i.quantidade_total }})</option>{% endfor %}</select></div>
  {% for i in itens %}{% set linhas = agenda.get(i.id|string, []) %}
  <div class="agenda-bloco" data-agenda="{{ i.id }}" hidden style="margin-top:14px">
    {% if not linhas %}<div class="avisos"><div class="aviso sucesso">{{ icone('check_circle') }}<div>Nenhuma reserva para este item. Ele está livre em qualquer data.</div></div></div>
    {% else %}<div class="tabela-caixa"><table class="tabela"><thead><tr><th>Período</th><th class="num">Qtd</th><th>Coordenação</th><th>Situação</th></tr></thead><tbody>
      {% for l in linhas %}<tr><td>{{ l.periodo }}</td><td class="num">{{ l.quantidade }}</td><td>{{ l.coordenacao }}</td><td><span class="selo-status {{ 'pendente' if l.situacao == 'Aguardando aprovação' else ('ruim' if 'atrasada' in l.situacao else ('info' if l.situacao == 'Reservado' else 'roxo')) }}">{{ l.situacao }}</span></td></tr>{% endfor %}
    </tbody></table></div>{% endif %}
  </div>{% endfor %}
  <p class="nota" style="margin-top:12px">Fora desses períodos o item está livre. Pedidos "Aguardando aprovação" ainda não ocupam o item. Um item atrasado só fica livre depois que a devolução for registrada.</p>
</section>
{% endmacro %}
{% block conteudo %}
{{ cabecalho('Empréstimo de Material' if usuario.admin else 'Itens Disponíveis para Empréstimo', 'Catálogo de empréstimos, reservas por data, saídas, devoluções e histórico' if usuario.admin else 'Consulte os itens do catálogo de empréstimo e solicite a retirada') }}
{{ nav_abas(abas, aba, 'emprestimos') }}
{% if aba in ('itens', 'catalogo') %}
<div class="mini-indicadores">{% for nome, valor in estatisticas %}<div class="mini-indicador"><div><span>{{ nome }}</span><strong>{{ valor|numero }}</strong></div></div>{% endfor %}</div>
{% endif %}

{% if aba == 'itens' %}
<section class="cartao">
  <div class="cartao-titulo"><h2>Materiais para empréstimo</h2><p>Itens do catálogo, independentes do estoque do almoxarifado. "Disponíveis" é a situação de hoje.</p></div>
  {% if not itens %}{{ aviso_info('Nenhum item cadastrado no catálogo exclusivo de empréstimos ainda.') }}{% else %}{{ catalogo(itens, true) }}{% endif %}
</section>
{% if editando %}
<section class="cartao" id="editar"><div class="cartao-titulo"><h2>Gerenciar material: {{ editando.item }}</h2><p>Altere os dados, troque a foto ou exclua o item.</p></div>
<form method="post" enctype="multipart/form-data">{{ csrf() }}<input type="hidden" name="aba" value="itens"><input type="hidden" name="id" value="{{ editando.id }}">
  <div class="grade">
    <div class="campo"><label>Código / patrimônio</label><input name="codigo" value="{{ editando.codigo or '' }}"></div>
    <div class="campo"><label>Nome do item / equipamento</label><input name="nome" value="{{ editando.item }}" required></div>
    <div class="campo"><label>Quantidade total em acervo</label><input type="number" name="quantidade_total" min="{{ [1, editando.comprometidos]|max }}" value="{{ editando.quantidade_total }}" required>
      {% if editando.comprometidos %}<small class="ajuda">Existem {{ editando.comprometidos }} unidade(s) emprestada(s) ou reservada(s). A quantidade total não pode ser menor que isso.</small>{% endif %}</div>
    <div class="campo"><label>Observações / descrição</label><textarea name="observacao" rows="2">{{ editando.observacao or '' }}</textarea></div>
    <div class="campo"><label>Foto do material (opcional, até 5 MB)</label><input type="file" name="foto" accept="image/png,image/jpeg"></div>
    <div class="campo" style="align-self:end"><label class="check"><input type="checkbox" name="remover_foto" value="1">Remover foto atual</label></div>
  </div>
  <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar alterações</button>
  <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir {{ editando.item }} e todo o histórico de empréstimos dele?">{{ icone('trash') }}Excluir item</button>
  <a class="botao" href="{{ url_for('emprestimos') }}">Fechar</a></div>
</form></section>
{% endif %}

{% elif aba == 'catalogo' %}
<section class="cartao">
  <div class="cartao-titulo"><h2>Materiais para empréstimo</h2><p>O catálogo mostra a situação de hoje. Um item em uso hoje pode estar livre na data que você precisa: consulte a agenda abaixo.</p></div>
  {% if not itens %}{{ aviso_info('Nenhum item cadastrado para empréstimo no momento.') }}{% else %}{{ catalogo(itens, false) }}{% endif %}
</section>
{% if itens %}{{ agenda_itens(itens, agenda) }}{% endif %}

{% elif aba == 'cadastrar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Cadastrar novo item no catálogo de empréstimos</h2><p>Itens cadastrados aqui são 100% independentes do estoque do almoxarifado.</p></div>
<form method="post" enctype="multipart/form-data">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="cadastrar">
  <div class="grade">
    <div class="campo"><label>Código / patrimônio (opcional)</label><input name="codigo" value="{{ retorno('codigo') }}"></div>
    <div class="campo"><label>Nome do item / equipamento *</label><input name="nome" value="{{ retorno('nome') }}" required></div>
    <div class="campo"><label>Quantidade total em acervo *</label><input type="number" name="quantidade_total" min="1" value="{{ retorno('quantidade_total', 1) }}" required></div>
    <div class="campo"><label>Observações / descrição</label><textarea name="observacao" rows="2" placeholder="Ex: Acompanha cabo de força e maleta">{{ retorno('observacao') }}</textarea></div>
    <div class="campo inteira"><label>Foto do material (opcional, até 5 MB)</label><input type="file" name="foto" accept="image/png,image/jpeg"></div>
  </div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Cadastrar item</button></div>
</form></section>

{% elif aba == 'saida' %}
<section class="cartao"><div class="cartao-titulo"><h2>Registrar saída de material por empréstimo</h2><p>Para empréstimos feitos direto no balcão. O sistema confere se o item está livre no período.</p></div>
{% if not itens %}{{ aviso_info('Não há itens no catálogo de empréstimo.') }}{% else %}
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="saida"><input type="hidden" name="aba" value="saida">
  <div class="grade">
    <div class="campo inteira"><label>Item para empréstimo *</label><select name="item_id">{% for i in itens %}<option value="{{ i.id }}" {{ 'selected' if i.id == item_escolhido or retorno('item_id') == i.id|string }}>{{ i.item }} (disponível hoje: {{ i.quantidade_disponivel }})</option>{% endfor %}</select></div>
    <div class="campo"><label>Quantidade *</label><input type="number" name="quantidade" min="1" value="{{ retorno('quantidade', 1) }}" required></div>
    <div class="campo"><label>Pessoa (já cadastrada no sistema) *</label><select name="pessoa">{% for u in usuarios %}<option value="{{ u.email }}" {{ 'selected' if retorno('pessoa') == u.email }}>{{ u.nome }} ({{ u.email }})</option>{% endfor %}</select></div>
    <div class="campo"><label>Coordenação *</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao')) }}</select></div>
    <div class="campo"><label>Data de retirada *</label><input type="date" name="data_retirada" value="{{ retorno('data_retirada', hoje.isoformat()) }}" required></div>
    <div class="campo"><label>Data prevista para devolução *</label><input type="date" name="data_prevista" value="{{ retorno('data_prevista', hoje.isoformat()) }}" required></div>
  </div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('saida') }}Confirmar empréstimo</button></div>
</form>{% endif %}</section>

{% elif aba == 'devolucao' %}
<section class="cartao"><div class="cartao-titulo"><h2>Registro de devolução de material</h2><p>Devolução parcial: informe só o que voltou. O restante continua emprestado no nome da pessoa.</p></div>
{% if not ativos %}{{ aviso_info('Nenhum empréstimo pendente de devolução no momento.') }}{% else %}
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="devolucao"><input type="hidden" name="aba" value="devolucao">
  <div class="grade">
    <div class="campo inteira"><label>Empréstimo a ser baixado *</label><select name="registro" id="dev-registro">{% for e in ativos %}<option value="{{ e.id }}" data-qtd="{{ e.quantidade }}" data-pessoa="{{ e.pessoa }}">{{ e.item_nome }} (Qtd: {{ e.quantidade }}) - Emprestado para: {{ e.pessoa }} (Retirada: {{ e.data_retirada|data_br }} · Previsão: {{ e.data_prevista|data_br }})</option>{% endfor %}</select></div>
    <div class="campo"><label id="dev-rotulo-qtd">Quantidade devolvida *</label><input type="number" name="quantidade" id="dev-qtd-emp" min="1" required></div>
    <div class="campo"><label>Nome de quem está devolvendo *</label><input name="pessoa" id="dev-pessoa" required></div>
    <div class="campo"><label>Data real da devolução *</label><input type="date" name="data" value="{{ hoje.isoformat() }}" required></div>
  </div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('devolucao') }}Confirmar devolução</button></div>
</form>{% endif %}</section>

{% elif aba == 'historico' %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico completo de empréstimos e devoluções</h2><p>Do mais recente para o mais antigo.</p></div>
{% if not historico %}{{ aviso_info('Nenhuma movimentação de empréstimo registrada até o momento.') }}{% else %}
  <div class="grade filtros">{{ busca('tabela-hist-emp', 'Buscar por item, pessoa ou coordenação') }}</div>
  {{ tabela('tabela-hist-emp', [col('id', 'ID', 'id'), col('item_nome', 'Produto / equipamento'), col('quantidade', 'Qtd', 'num'), col('pessoa', 'Solicitante'), col('coordenacao', 'Coordenação'), col('data_retirada', 'Retirada', 'data'), col('data_prevista', 'Previsão de devolução', 'data'), col('data_devolucao', 'Devolução real', 'data'), col('status', 'Status', 'status'), col('responsavel_devolucao', 'Devolvido por')], historico) }}
{% endif %}</section>

{% elif aba == 'solicitar' %}
{% if usuario.admin %}<p class="nota">Sua solicitação seguirá o fluxo normal de aprovação, como qualquer outra.</p>{% endif %}
{% if not itens %}{{ aviso_info('Nenhum item cadastrado para empréstimo no momento.') }}{% else %}
{% if usuario.admin %}
<section class="cartao"><div class="cartao-titulo"><h2>Situação de hoje</h2><p>Para outra data, informe o período no passo 1: a lista de itens mostra o que está livre nesse período.</p></div>
  <div class="tabela-caixa"><table class="tabela"><thead><tr><th>Código</th><th>Item</th><th>Status</th></tr></thead><tbody>
  {% for i in itens %}<tr><td class="codigo">{{ i.codigo or '-' }}</td><td>{{ i.item }}</td><td><span class="selo-status {{ 'ok' if i.quantidade_disponivel|int > 0 else 'pendente' }}">{{ i.situacao }}</span></td></tr>{% endfor %}
  </tbody></table></div>
</section>
{{ agenda_itens(itens, agenda) }}
{% endif %}
<div class="pendencias {{ pendencias.classe }}"><b>{{ pendencias.titulo }}</b><span>{{ pendencias.texto }}</span>
{% if pendencias.linhas %}<table><thead><tr><th>Item</th><th>Qtd</th><th>Retirada</th><th>Devolução prevista</th><th>Situação</th></tr></thead><tbody>
{% for p in pendencias.linhas %}<tr><td>{{ p.item_nome }}</td><td>{{ p.quantidade }}</td><td>{{ p.data_retirada|data_br }}</td><td>{{ p.data_prevista|data_br }}</td><td><span class="tag-prazo {{ p.classe }}">{{ p.situacao }}</span></td></tr>{% endfor %}
</tbody></table>{% endif %}</div>
{% call(parte) carrinho('Nova solicitação de empréstimo', 'Siga os 4 passos. Todos os itens do carrinho seguem juntos em um único pedido.', itens, 'id', 'item', 'livre', 'periodo', '', aba, 4, 'Informe a atividade, aceite o termo e envie', url_for('api_emprestimos_livres'), 'Item') %}
  {% if parte == 'antes' %}
  {{ passo(1, 'Informe o período e a coordenação') }}
  <div class="grade tres">
    <div class="campo"><label>Data de retirada *</label><input type="date" name="data_retirada" class="carr-inicio" value="{{ retirada.isoformat() }}" required></div>
    <div class="campo"><label>Data de devolução *</label><input type="date" name="data_prevista" class="carr-fim" value="{{ prevista.isoformat() }}" required></div>
    <div class="campo"><label>Coordenação</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao', usuario.coordenacao)) }}</select></div>
  </div>
  {% else %}
  <div class="grade">
    <div class="campo"><label>Atividade associada *</label><input name="atividade" placeholder="Ex: Vistoria de campo na trilha X" value="{{ retorno('atividade') }}" required></div>
    <div class="campo"><label>Observações (opcional)</label><input name="observacao" value="{{ retorno('observacao') }}"></div>
  </div>
  <details class="termo"><summary>{{ icone('menu_book') }}Termo de Responsabilidade - clique para ler</summary>
    <div class="termo-texto"><h4>TERMO DE RESPONSABILIDADE PELO EMPRÉSTIMO DE MATERIAIS</h4>
    {% for titulo_secao, paragrafos in termo %}{% if titulo_secao %}<h4>{{ titulo_secao }}</h4>{% endif %}{% for p in paragrafos %}<p>{{ p }}</p>{% endfor %}{% endfor %}</div>
  </details>
  <label class="check"><input type="checkbox" name="aceite" value="1" required>Li e concordo com o Termo de Responsabilidade pelo Empréstimo de Materiais. *</label>
  {% endif %}
{% endcall %}
{% endif %}
{% endif %}
{% endblock %}
{% block scripts %}
<script>
(function () {
  const agendaSel = document.getElementById('agenda-item');
  if (agendaSel) {
    const mostrar = () => document.querySelectorAll('[data-agenda]').forEach(b => b.hidden = b.dataset.agenda !== agendaSel.value);
    agendaSel.addEventListener('change', mostrar); mostrar();
  }
  const reg = document.getElementById('dev-registro');
  if (reg) {
    const qtd = document.getElementById('dev-qtd-emp'), pessoa = document.getElementById('dev-pessoa'), rotulo = document.getElementById('dev-rotulo-qtd');
    const atualizar = () => { const o = reg.selectedOptions[0]; qtd.max = o.dataset.qtd; qtd.value = o.dataset.qtd; pessoa.value = o.dataset.pessoa; rotulo.textContent = 'Quantidade devolvida (de ' + o.dataset.qtd + ') *'; };
    reg.addEventListener('change', atualizar); atualizar();
  }
})();
</script>
{% endblock %}"""

# ---------- Solicitações (administrador) ----------
TEMPLATES["solicitacoes.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, tabela, busca, filtro, aviso_info, csrf, selo %}
{% block conteudo %}
{{ cabecalho('Solicitações', 'Analise os pedidos sem sair da lista.') }}
<div class="mini-indicadores tres">{% for nome, valor, desenho in indicadores %}<div class="mini-indicador">{{ icone(desenho) }}<div><strong>{{ valor }}</strong><span>{{ nome }}</span></div></div>{% endfor %}</div>
<nav class="abas">
  <a href="{{ url_for('solicitacoes') }}" class="{{ 'ativa' if aba == 'pendentes' }}">{{ icone('notifications') }}<span>Pendentes</span></a>
  <a href="{{ url_for('solicitacoes', aba='historico') }}" class="{{ 'ativa' if aba == 'historico' }}">{{ icone('history') }}<span>Histórico</span></a>
</nav>
{% if aba == 'pendentes' %}
{% if not pendentes %}{{ aviso_info('Nenhuma solicitação pendente no momento.') }}{% else %}
<div class="area-solicitacoes">
  <div>
    <div class="grade tres filtros">
      {{ busca('lista-sol', 'Buscar', 'Nº, item ou solicitante...') }}
      {{ filtro('lista-sol', 'tipo', 'Tipo', ['Material', 'Livro', 'Empréstimo'], 'Todos os tipos') }}
      {{ filtro('lista-sol', 'coord', 'Coordenação', coordenacoes_pendentes, 'Todas as coordenações') }}
    </div>
    <div class="lista-sol">
      <div class="cab"><span>Pedido / solicitante</span><span>Item solicitado</span><span>Tipo</span><span>Data</span></div>
      <div class="rolar-sol">
      <table id="lista-sol" data-rotulo="pedido" data-rotulo-plural="pedidos"><tbody>
      {% for p in pendentes %}<tr data-busca="{{ p._busca }}" data-tipo="{{ p.tipo_visual }}" data-coord="{{ p.coordenacao or '' }}"><td>
        <a class="linha-sol {{ 'ativa' if selecionada and p.id == selecionada.id }}" href="{{ url_for('solicitacoes', id=p.id) }}">
          <span class="quem"><strong>{{ p.id }} · {{ p.solicitante_nome }}</strong><small>{{ p.coordenacao or '-' }}</small></span>
          <span class="oque">{{ p.itens[0].item_nome }}{% if p.itens|length > 1 %} <em class="mais">+{{ p.itens|length - 1 }}</em>{% endif %}</span>
          <span><span class="selo-status {{ {'Material': 'ok', 'Livro': 'info', 'Empréstimo': 'roxo'}[p.tipo_visual] }}">{{ p.tipo_visual }}</span></span>
          <span class="quando">{{ p.data_curta }}</span>
        </a></td></tr>{% endfor %}
      </tbody></table>
      <div class="vazio" hidden>Nenhuma solicitação encontrada com esses filtros.</div>
      </div>
    </div>
    <div class="tabela-rodape"><span data-contador="lista-sol">{{ pendentes|length }} {{ 'pedido' if pendentes|length == 1 else 'pedidos' }}</span></div>
  </div>
  {% if selecionada %}{% set s = selecionada %}
  <aside class="detalhe-sol">
    <div class="num"><strong>{{ s.id }}</strong>{{ selo('PENDENTE') }}</div>
    <div class="pessoa">{{ s.solicitante_nome }}</div>
    <div class="meta">Coordenação: {{ s.coordenacao or '—' }}<br>Solicitado em {{ s.solicitado_em }}<br>{{ s.solicitante_email }}</div>
    <hr>
    <div class="rotulo">{{ 'Itens do pedido' if s.itens|length > 1 else s.tipo_visual ~ ' solicitado' }} ({{ s.itens|length }})</div>
    <div class="itens-sol">
      {% for i in s.itens %}<div class="{{ 'falta' if i.falta }}"><span>{{ i.item_nome }}</span>
        <span><b>{{ i.quantidade }}</b> <small>· {% if i.detalhe.saldo is none %}item não encontrado{% else %}{{ i.detalhe.saldo }} {{ s.rotulo_saldo }}{% endif %}</small></span></div>{% endfor %}
    </div>
    {% if s.itens|selectattr('falta')|list %}<p class="nota alerta-falta">{{ icone('warning') }} Falta saldo para aprovar. Registre a entrada do material ou rejeite o pedido.</p>{% endif %}
    {% if s.tipo == 'EMPRESTIMO' %}
      <div class="nota-sol"><b>Retirada:</b> {{ s.data_retirada|data_br }} · <b>Devolução prevista:</b> {{ s.data_prevista|data_br }}</div>
      {% if s.termo_aceito and s.aceite_em %}<div class="nota-sol">Termo de Responsabilidade aceito em {{ s.aceite_em }}</div>{% endif %}
    {% endif %}
    {% if s.atividade_associada %}<div class="nota-sol"><b>Atividade associada:</b> {{ s.atividade_associada }}</div>{% endif %}
    {% if s.observacao %}<div class="nota-sol"><b>Observações do solicitante:</b> {{ s.observacao }}</div>{% endif %}
    {% if s.itens|length == 1 and s.itens[0].detalhe.foto %}<img src="{{ s.itens[0].detalhe.foto }}" alt="Foto do item">{% endif %}
    <form method="post" action="{{ url_for('decidir_solicitacao', sol_id=s.id) }}">{{ csrf() }}
      <div class="campo"><label>Justificativa (obrigatória para rejeitar)</label><textarea name="justificativa" placeholder="Informe o motivo caso precise rejeitar...">{{ retorno('justificativa') }}</textarea></div>
      <div class="acoes-form"><button class="botao primario" name="acao" value="aprovar" style="flex:1.6">{{ icone('check_circle') }}{{ 'Aprovar pedido (' ~ s.itens|length ~ ' itens)' if s.itens|length > 1 else 'Aprovar solicitação' }}</button>
      <button class="botao perigo" name="acao" value="rejeitar" style="flex:1">{{ icone('error') }}Rejeitar</button></div>
    </form>
  </aside>
  {% endif %}
</div>
{% endif %}
{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico de solicitações</h2><p>Aprovadas, rejeitadas e canceladas.</p></div>
{% if not historico %}{{ aviso_info('Nenhuma solicitação decidida até o momento.') }}{% else %}
  {% for h in historico %}{% set _ = h.update({'_dados': {'status': h.status, 'tipo': h.tipo_visual}}) %}{% endfor %}
  <div class="grade tres filtros">{{ busca('tabela-hist-sol', 'Buscar', 'Nº, item, solicitante ou coordenação...') }}
    {{ filtro('tabela-hist-sol', 'status', 'Status', ['APROVADA', 'REJEITADA', 'CANCELADA'], 'Todos') }}
    {{ filtro('tabela-hist-sol', 'tipo', 'Tipo', ['Material', 'Livro', 'Empréstimo'], 'Todos os tipos') }}</div>
  {{ tabela('tabela-hist-sol', colunas_historico, historico, rotulo='solicitação', rotulo_plural='solicitações') }}
{% endif %}</section>
{% endif %}
{% endblock %}"""

# ---------- Minhas solicitações ----------
TEMPLATES["minhas.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, tabela, busca, aviso_info, csrf %}
{% block conteudo %}
{{ cabecalho('Minhas Solicitações', 'Acompanhe o status das suas solicitações de material e empréstimo') }}
{% if not linhas %}{{ aviso_info('Você ainda não realizou nenhuma solicitação.') }}{% else %}
{% if pendentes %}
<section class="cartao"><div class="cartao-titulo"><h2>Solicitações pendentes</h2><p>Você pode cancelar uma solicitação enquanto ela ainda estiver pendente de aprovação.</p></div>
  <div class="tabela-caixa"><table class="tabela"><tbody>
  {% for s in pendentes %}<tr><td><strong>Nº {{ s.id }} — {{ s.tipo_visual }}</strong> · {{ s.item_nome }} (Qtd: {{ s.quantidade }}) · Solicitado em {{ s.solicitado_em }}</td>
  <td class="num"><form method="post" action="{{ url_for('cancelar_solicitacao', sol_id=s.id) }}">{{ csrf() }}<button class="botao pequeno perigo" data-confirmar="Cancelar a solicitação nº {{ s.id }}?">Cancelar</button></form></td></tr>{% endfor %}
  </tbody></table></div>
</section>
{% endif %}
<section class="cartao"><div class="cartao-titulo"><h2>Histórico completo</h2><p>Todas as suas solicitações, das mais recentes para as mais antigas.</p></div>
  <div class="grade filtros">{{ busca('tabela-minhas', 'Buscar', 'Item, status...') }}</div>
  {{ tabela('tabela-minhas', colunas, linhas, rotulo='solicitação', rotulo_plural='solicitações') }}
</section>
{% endif %}
{% endblock %}"""

# ---------- Relatórios ----------
TEMPLATES["relatorios.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, aviso_info %}
{% block conteudo %}
{{ cabecalho('Relatórios e Dashboard', 'Visão consolidada de Estoque, Solicitações, Movimentações e Empréstimos') }}
<section class="cartao"><div class="cartao-titulo"><h2>Backup automático</h2>
  <p>Todo dia, a partir das {{ hora_backup }}h, o sistema gera sozinho um Excel com todas as tabelas, envia por e-mail e guarda aqui os últimos {{ backups_guardados }} dias. Fotos, senhas e sessões de login não entram no arquivo.</p></div>
  {% if not backups %}{{ aviso_info('O primeiro backup automático será feito hoje, a partir das ' ~ hora_backup ~ 'h (ou nos próximos minutos, se já passou desse horário).') }}
  {% else %}{% set u = backups[0] %}
  <p class="nota">Último backup: {{ u.criado_em.strftime('%d/%m/%Y às %H:%M') }} · {{ u.tabelas }} tabelas, {{ u.registros }} registros · {{ 'enviado para ' ~ u.enviado_para if u.situacao_email == 'enviado' else 'e-mail não enviado (' ~ (u.situacao_email or '') ~ ')' }}.</p>
  <div class="tabela-caixa"><table class="tabela"><tbody>{% for b in backups %}<tr><td>{{ b.criado_em.strftime('%d/%m/%Y às %H:%M') }}</td><td>{{ b.registros|numero }} registros</td><td class="num"><a class="botao pequeno suave" href="{{ url_for('baixar_backup', backup_id=b.id) }}">{{ icone('download') }}Baixar (Excel)</a></td></tr>{% endfor %}</tbody></table></div>
  {% endif %}
</section>
<form method="get" class="campo" style="max-width:360px;margin-bottom:18px"><label>Filtrar solicitações e movimentações por período</label>
  <select name="periodo" onchange="this.form.submit()">{% for valor, texto in periodos %}<option value="{{ valor }}" {{ 'selected' if valor == periodo }}>{{ texto }}</option>{% endfor %}</select></form>
<div class="kpis-escuros">{% for nome, valor in kpis %}<div class="kpi-escuro"><span>{{ nome }}</span><strong>{{ valor }}</strong></div>{% endfor %}</div>
<div class="graficos">
  <div class="grafico"><h3>Material por categoria</h3>
    {% for l in por_categoria %}<div class="barra"><span title="{{ l.nome }}">{{ l.nome }}</span><i style="width:{{ l.largura }}%"></i><b>{{ l.total|numero }}</b></div>{% else %}<p>Sem dados de estoque para exibir.</p>{% endfor %}</div>
  <div class="grafico coord"><h3>Solicitações por coordenação</h3>
    {% for l in por_coordenacao %}<div class="barra"><span title="{{ l.nome }}">{{ l.nome }}</span><i style="width:{{ l.largura }}%"></i><b>{{ l.total|numero }}</b></div>{% else %}<p>Nenhuma solicitação ou saída no período selecionado.</p>{% endfor %}</div>
</div>
<div class="kpis-escuros dois">
  <div class="kpi-escuro"><span>Movimentações no período</span><div class="valores"><div><b class="limao">{{ movimentos.entradas }}</b><small>Entradas</small></div><div><b>{{ movimentos.saidas }}</b><small>Saídas</small></div></div></div>
  <div class="kpi-escuro"><span>Situação do empréstimo (hoje)</span><div class="valores"><div><b class="limao">{{ emprestimo.emprestado }}</b><small>Emprestado</small></div><div><b>{{ emprestimo.disponivel }}</b><small>Disponível</small></div></div></div>
</div>
<section class="cartao"><div class="cartao-titulo"><h2>Exportar relatório geral</h2><p>Gera uma planilha Excel com abas separadas: Estoque, Movimentações, Solicitações e Empréstimos.</p></div>
  <a class="botao primario" href="{{ url_for('relatorio_excel') }}">{{ icone('download') }}Gerar e baixar relatório em Excel</a>
</section>
{% endblock %}"""

# ---------- Cadastros ----------
TEMPLATES["cad_produtos.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, aviso_info, csrf %}
{% block conteudo %}
{{ cabecalho('Gerenciamento de Produtos', 'Cadastre, edite ou exclua os produtos do estoque') }}
{{ nav_abas([('novo', 'Novo material', 'plus'), ('editar', 'Editar / excluir produtos', 'edit')], aba, 'cad_produtos') }}
{% if aba == 'editar' %}
{% if not produtos %}{{ aviso_info('Nenhum produto cadastrado.') }}{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Produtos cadastrados</h2><p>Escolha abaixo o produto para modificar.</p></div>
  <div class="grade filtros">{{ busca('tabela-produtos') }}</div>
  {{ tabela('tabela-produtos', [col('codigo', 'Código', 'codigo'), col('item', 'Item'), col('quantidade', 'Quantidade', 'num'), col('categoria', 'Categoria'), col('valor_unitario', 'Valor unitário', 'moeda')], produtos, rotulo='produto', rotulo_plural='produtos') }}
</section>
<section class="cartao"><div class="cartao-titulo"><h2>Modificar produto</h2><p>Ajuste os dados e salve, ou exclua o produto.</p></div>
  <div class="campo" style="margin-bottom:16px"><label>Produto</label><select data-navegar="codigo">{% for p in produtos %}<option value="{{ p.codigo }}" {{ 'selected' if p.codigo == selecionado.codigo }}>{{ p.codigo }} - {{ p.item }}</option>{% endfor %}</select></div>
  <form method="post">{{ csrf() }}<input type="hidden" name="aba" value="editar"><input type="hidden" name="codigo_original" value="{{ selecionado.codigo }}">
  <div class="grade">
    <div class="campo"><label>Código</label><input name="codigo" value="{{ selecionado.codigo }}" required></div>
    <div class="campo"><label>Nome</label><input name="nome" value="{{ selecionado.item }}" required></div>
    <div class="campo"><label>Quantidade (ajuste)</label><input type="number" name="quantidade" min="0" value="{{ selecionado.quantidade }}"></div>
    <div class="campo"><label>Categoria</label><select name="categoria">{% set lista = categorias if (not selecionado.categoria or selecionado.categoria in categorias) else [selecionado.categoria] + categorias %}{% for c in lista %}<option {{ 'selected' if c == selecionado.categoria }}>{{ c }}</option>{% endfor %}</select></div>
    <div class="campo"><label>Valor unitário (R$)</label><input name="valor" inputmode="decimal" value="{{ '%.2f'|format(selecionado.valor_unitario|float)|replace('.', ',') }}"></div>
  </div>
  <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar alterações</button>
  <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir {{ selecionado.item }}? Esta ação não pode ser desfeita.">{{ icone('trash') }}Excluir produto</button></div>
  </form>
</section>{% endif %}
{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Novo material</h2><p>Novos materiais são registrados com saldo inicial 0. O saldo entra por "Movimentação de Estoque → Registro de entrada".</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="novo">
  <div class="grade">
    <div class="campo"><label>Código</label><input name="codigo" value="{{ retorno('codigo') }}" required></div>
    <div class="campo"><label>Nome do material</label><input name="nome" value="{{ retorno('nome') }}" required></div>
    <div class="campo"><label>Categoria</label><select name="categoria">{% for c in categorias %}<option {{ 'selected' if c == retorno('categoria') }}>{{ c }}</option>{% endfor %}</select></div>
    <div class="campo"><label>Valor unitário (R$)</label><input name="valor" inputmode="decimal" placeholder="0,00" value="{{ retorno('valor') }}"></div>
  </div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Finalizar cadastro</button></div>
</form></section>
{% endif %}
{% endblock %}"""

TEMPLATES["cad_categorias.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, aviso_info, csrf %}
{% block conteudo %}
{{ cabecalho('Gerenciamento de Categorias', 'Organize as categorias usadas para classificar os produtos') }}
{{ nav_abas([('nova', 'Nova categoria', 'plus'), ('editar', 'Editar / excluir categorias', 'edit')], aba, 'cad_categorias') }}
{% if aba == 'editar' %}
<section class="cartao"><div class="cartao-titulo"><h2>Editar ou excluir categoria</h2><p>Ao renomear, os produtos da categoria acompanham o novo nome.</p></div>
{% if not categorias %}{{ aviso_info('Nenhuma categoria cadastrada.') }}{% else %}
  <div class="campo" style="margin-bottom:16px"><label>Categoria</label><select data-navegar="nome">{% for c in categorias %}<option {{ 'selected' if c == selecionada }}>{{ c }}</option>{% endfor %}</select></div>
  <form method="post">{{ csrf() }}<input type="hidden" name="aba" value="editar"><input type="hidden" name="original" value="{{ selecionada }}">
    <div class="campo"><label>Nome</label><input name="nome" value="{{ selecionada }}" required></div>
    <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar edição</button>
    <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir a categoria {{ selecionada }}?">{{ icone('trash') }}Excluir categoria</button></div>
  </form>
{% endif %}</section>
{% else %}
<div class="grade">
<section class="cartao"><div class="cartao-titulo"><h2>Nova categoria</h2><p>Ex.: EPI, Limpeza, Copa.</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="nova">
  <div class="campo"><label>Nome da nova categoria</label><input name="nome" value="{{ retorno('nome') }}" required></div>
  <div class="acoes-form"><button class="botao suave" type="submit">{{ icone('plus') }}Adicionar categoria</button></div>
</form></section>
<section class="cartao"><div class="cartao-titulo"><h2>Categorias ativas</h2><p>{{ categorias|length }} categoria{{ 's' if categorias|length != 1 }}.</p></div>
  <div class="tabela-caixa"><table class="tabela"><tbody>{% for c in categorias %}<tr><td>{{ c }}</td></tr>{% else %}<tr><td class="vazio">Nenhuma categoria cadastrada.</td></tr>{% endfor %}</tbody></table></div>
</section>
</div>
{% endif %}
{% endblock %}"""

TEMPLATES["cad_coordenacoes.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, aviso_info, csrf %}
{% block conteudo %}
{{ cabecalho('Cadastrar Coordenação', 'Gerencie as coordenações utilizadas nas solicitações e movimentações') }}
{{ nav_abas([('nova', 'Nova coordenação', 'plus'), ('editar', 'Editar / excluir coordenação', 'edit')], aba, 'cad_coordenacoes') }}
{% if aba == 'editar' %}
{% if not coordenacoes %}{{ aviso_info('Nenhuma coordenação cadastrada.') }}{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Coordenações cadastradas</h2><p>Escolha abaixo a coordenação para alterar.</p></div>
  {{ tabela('tabela-coord', [col('sigla', 'Sigla', 'codigo'), col('nome', 'Nome')], coordenacoes, rotulo='coordenação', rotulo_plural='coordenações') }}
</section>
<section class="cartao"><div class="cartao-titulo"><h2>Alterar coordenação</h2><p>A sigla é gravada em letras maiúsculas.</p></div>
  <div class="campo" style="margin-bottom:16px"><label>Coordenação</label><select data-navegar="sigla">{% for c in coordenacoes %}<option value="{{ c.sigla }}" {{ 'selected' if c.sigla == selecionada.sigla }}>{{ c.sigla }} - {{ c.nome }}</option>{% endfor %}</select></div>
  <form method="post">{{ csrf() }}<input type="hidden" name="aba" value="editar"><input type="hidden" name="original" value="{{ selecionada.sigla }}">
    <div class="grade"><div class="campo"><label>Sigla</label><input name="sigla" value="{{ selecionada.sigla }}" required></div>
    <div class="campo"><label>Nome</label><input name="nome" value="{{ selecionada.nome }}" required></div></div>
    <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Salvar alteração</button>
    <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir a coordenação {{ selecionada.sigla }}?">{{ icone('trash') }}Excluir coordenação</button></div>
  </form>
</section>{% endif %}
{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Nova coordenação</h2><p>Ex.: COTEC - Coordenação Técnica.</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="nova">
  <div class="grade"><div class="campo"><label>Sigla da coordenação</label><input name="sigla" value="{{ retorno('sigla') }}" required></div>
  <div class="campo"><label>Nome completo</label><input name="nome" value="{{ retorno('nome') }}" required></div></div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Cadastrar</button></div>
</form></section>
{% endif %}
{% endblock %}"""

TEMPLATES["cad_usuarios.html"] = r"""{% extends "layout.html" %}
{% from "componentes.html" import cabecalho, abas as nav_abas, tabela, busca, aviso_info, csrf, opcoes_coordenacao %}
{% block conteudo %}
{{ cabecalho('Cadastrar Usuário', 'Gerencie os usuários com acesso ao sistema') }}
{{ nav_abas([('novo', 'Novo usuário', 'plus'), ('editar', 'Editar / excluir usuários', 'edit')], aba, 'cad_usuarios') }}
{% if aba == 'editar' %}
{% if not usuarios %}{{ aviso_info('Nenhum usuário cadastrado.') }}{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Usuários cadastrados</h2><p>Escolha abaixo o usuário para editar.</p></div>
  <div class="grade filtros">{{ busca('tabela-usuarios', 'Buscar por nome, e-mail ou coordenação') }}</div>
  {{ tabela('tabela-usuarios', [col('nome', 'Nome'), col('email', 'E-mail'), col('perfil', 'Perfil'), col('coordenacao', 'Coordenação')], usuarios, rotulo='usuário', rotulo_plural='usuários') }}
</section>
<section class="cartao"><div class="cartao-titulo"><h2>Editar usuário</h2><p>A senha atual fica guardada criptografada e não pode ser exibida. Deixe "Nova senha" em branco para manter a atual.</p></div>
  <div class="campo" style="margin-bottom:16px"><label>Usuário</label><select data-navegar="email">{% for u in usuarios %}<option value="{{ u.email }}" {{ 'selected' if u.email == selecionado.email }}>{{ u.nome }} ({{ u.email }})</option>{% endfor %}</select></div>
  <form method="post">{{ csrf() }}<input type="hidden" name="aba" value="editar"><input type="hidden" name="original" value="{{ selecionado.email }}">
  <div class="grade">
    <div class="campo"><label>Nome</label><input name="nome" value="{{ selecionado.nome }}" required></div>
    <div class="campo"><label>E-mail</label><input type="email" name="email" value="{{ selecionado.email }}" required></div>
    <div class="campo"><label>Nova senha</label><input type="password" name="senha" autocomplete="new-password"></div>
    <div class="campo"><label>Perfil</label><select name="perfil"><option {{ 'selected' if selecionado.perfil == 'Administrador' }}>Administrador</option><option {{ 'selected' if selecionado.perfil != 'Administrador' }}>Usuário Comum</option></select></div>
    <div class="campo"><label>Coordenação</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, selecionado.coordenacao) }}</select></div>
  </div>
  <div class="acoes-form"><button class="botao primario" name="acao" value="editar">{{ icone('check_circle') }}Atualizar dados</button>
  <button class="botao perigo" name="acao" value="excluir" data-confirmar="Excluir o acesso de {{ selecionado.nome }}?">{{ icone('trash') }}Excluir usuário</button></div>
  </form>
</section>{% endif %}
{% else %}
<section class="cartao"><div class="cartao-titulo"><h2>Novo usuário</h2><p>A pessoa recebe um e-mail de boas-vindas com o login e a senha. Sem senha, o sistema usa "123" e pede a troca no primeiro acesso.</p></div>
<form method="post">{{ csrf() }}<input type="hidden" name="acao" value="cadastrar"><input type="hidden" name="aba" value="novo">
  <div class="grade">
    <div class="campo"><label>Nome</label><input name="nome" value="{{ retorno('nome') }}" required></div>
    <div class="campo"><label>E-mail</label><input type="email" name="email" value="{{ retorno('email') }}" required></div>
    <div class="campo"><label>Senha</label><input type="password" name="senha" autocomplete="new-password"></div>
    <div class="campo"><label>Perfil</label><select name="perfil"><option>Administrador</option><option {{ 'selected' if retorno('perfil', 'Usuário Comum') == 'Usuário Comum' }}>Usuário Comum</option></select></div>
    <div class="campo"><label>Coordenação</label><select name="coordenacao">{{ opcoes_coordenacao(coordenacoes, retorno('coordenacao')) }}</select>
      <small class="ajuda">Algumas telas (como Materiais Brigada e Materiais Pesquisa) só aparecem para coordenações específicas.</small></div>
  </div>
  <div class="acoes-form"><button class="botao primario" type="submit">{{ icone('plus') }}Salvar</button></div>
</form></section>
{% endif %}
{% endblock %}"""


# ---------- Programação do navegador usada em todas as telas ----------
JS_SIGAL = r"""
(function () {
  const semAcento = t => (t || '').normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase();
  window.semAcento = semAcento;

  // Aviso rápido no canto da tela.
  window.aviso = function (texto) {
    let caixa = document.querySelector('.toasts');
    if (!caixa) { caixa = document.createElement('div'); caixa.className = 'toasts'; document.body.appendChild(caixa); }
    const t = document.createElement('div'); t.className = 'toast'; t.textContent = texto; caixa.appendChild(t);
    setTimeout(() => t.remove(), 3200);
  };

  // Busca e filtros das tabelas (acontecem no navegador: resposta imediata).
  function filtrarTabela(id) {
    const tabela = document.getElementById(id);
    if (!tabela || !tabela.tBodies[0]) return;
    const termos = [...document.querySelectorAll(`[data-busca-tabela="${id}"]`)].map(i => semAcento(i.value.trim())).filter(Boolean);
    const filtros = [...document.querySelectorAll(`[data-filtro-tabela="${id}"]`)].filter(s => s.value).map(s => [s.dataset.filtroCampo, s.value]);
    let visiveis = 0;
    [...tabela.tBodies[0].rows].forEach(linha => {
      if (linha.dataset.buscaLimpa === undefined) linha.dataset.buscaLimpa = semAcento(linha.dataset.busca || linha.textContent);
      const ok = termos.every(t => linha.dataset.buscaLimpa.includes(t)) && filtros.every(([c, v]) => linha.dataset[c] === v);
      linha.hidden = !ok; if (ok) visiveis++;
    });
    const vazio = tabela.closest('.tabela-caixa, .lista-sol')?.querySelector('.vazio');
    if (vazio) vazio.hidden = visiveis > 0;
    const um = tabela.dataset.rotulo || 'registro', varios = tabela.dataset.rotuloPlural || 'registros';
    document.querySelectorAll(`[data-contador="${id}"]`).forEach(c => c.textContent = visiveis + ' ' + (visiveis === 1 ? um : varios));
  }
  document.querySelectorAll('[data-busca-tabela]').forEach(i => i.addEventListener('input', () => filtrarTabela(i.dataset.buscaTabela)));
  document.querySelectorAll('[data-filtro-tabela]').forEach(s => s.addEventListener('change', () => filtrarTabela(s.dataset.filtroTabela)));

  // Busca nos cartões (livros e empréstimos).
  document.querySelectorAll('[data-busca-cartoes]').forEach(i => i.addEventListener('input', () => {
    const termo = semAcento(i.value.trim()), id = i.dataset.buscaCartoes;
    let visiveis = 0;
    document.querySelectorAll(`#${id} .cartao-item`).forEach(c => { const ok = !termo || semAcento(c.dataset.busca).includes(termo); c.hidden = !ok; if (ok) visiveis++; });
    const vazio = document.querySelector(`[data-vazio-cartoes="${id}"]`); if (vazio) vazio.hidden = visiveis > 0;
  }));

  // Cartões ou tabela.
  document.querySelectorAll('[data-alternar]').forEach(grupo => {
    const alvos = grupo.dataset.alternar.split('|');
    grupo.querySelectorAll('button').forEach(b => b.addEventListener('click', () => {
      grupo.querySelectorAll('button').forEach(o => o.classList.toggle('ativo', o === b));
      alvos.forEach(a => { const el = document.getElementById(a); if (el) el.hidden = a !== b.dataset.visao; });
      const vazio = document.querySelector(`[data-vazio-cartoes="${alvos[0]}"]`); if (vazio && b.dataset.visao !== alvos[0]) vazio.hidden = true;
    }));
  });

  // Clique no título da coluna ordena (clique de novo inverte).
  document.querySelectorAll('table.ordenavel').forEach(tabela => {
    tabela.querySelectorAll('th').forEach((th, i) => th.addEventListener('click', () => {
      const num = th.dataset.tipo === 'num', subir = th.dataset.ordem !== 'asc';
      tabela.querySelectorAll('th').forEach(o => o.dataset.ordem = '');
      th.dataset.ordem = subir ? 'asc' : 'desc';
      const corpo = tabela.tBodies[0];
      [...corpo.rows].sort((a, b) => {
        const x = a.cells[i].dataset.valor || '', y = b.cells[i].dataset.valor || '';
        const r = num ? (parseFloat(x) || 0) - (parseFloat(y) || 0) : x.localeCompare(y, 'pt-BR', { numeric: true });
        return subir ? r : -r;
      }).forEach(l => corpo.appendChild(l));
    }));
  });

  // Confirmação antes de excluir/cancelar.
  document.querySelectorAll('[data-confirmar]').forEach(b => b.addEventListener('click', e => { if (!confirm(b.dataset.confirmar)) e.preventDefault(); }));

  // Escolher o item a editar recarrega a tela com ele.
  document.querySelectorAll('select[data-navegar]').forEach(s => s.addEventListener('change', () => {
    const u = new URL(location.href); u.searchParams.set(s.dataset.navegar, s.value); location.href = u.toString();
  }));

  // Carrinho de solicitação (montado no navegador; o servidor confere tudo ao enviar).
  document.querySelectorAll('form.carrinho').forEach(form => {
    const sel = form.querySelector('.carr-item'), qtd = form.querySelector('.carr-qtd'), lista = form.querySelector('.carr-lista');
    const json = form.querySelector('.carr-json'), enviar = form.querySelector('.carr-enviar'), contagem = form.querySelector('.carr-contagem');
    const comCodigo = form.dataset.comCodigo === '1';
    let itens = [];
    try { itens = JSON.parse(form.dataset.inicial || '[]').filter(i => i && i.chave); } catch (e) { itens = []; }
    const todas = [...sel.options];
    const opcao = chave => todas.find(o => o.value === String(chave));
    const maxDe = chave => { const o = opcao(chave); return o ? parseInt(o.dataset.max || '0', 10) : 0; };
    function celula(texto, classe) { const td = document.createElement('td'); if (classe) td.className = classe; td.textContent = texto; return td; }
    function desenhar() {
      lista.innerHTML = '';
      if (!itens.length) {
        const v = document.createElement('div'); v.className = 'carr-vazio';
        v.textContent = 'Seu carrinho está vazio. Escolha um item acima e clique em "Adicionar ao carrinho".'; lista.appendChild(v);
      } else {
        const t = document.createElement('table'), cab = t.createTHead().insertRow();
        (comCodigo ? ['Código', 'Material', 'Qtd', ''] : ['Item', 'Qtd', '']).forEach((h, i, arr) => { const th = document.createElement('th'); th.textContent = h; if (h === 'Qtd') th.className = 'qtd'; cab.appendChild(th); });
        const corpo = t.createTBody();
        itens.forEach((item, indice) => {
          const linha = corpo.insertRow(), max = maxDe(item.chave);
          if (comCodigo) linha.appendChild(celula(item.codigo || item.chave, 'cod'));
          const nome = celula(item.nome || item.chave);
          if (item.quantidade > max) {
            linha.className = 'excede';
            const alerta = document.createElement('span'); alerta.className = 'alerta-linha';
            alerta.textContent = max > 0 ? `Acima do disponível (${max}). Diminua a quantidade.` : 'Indisponível no período. Remova ou troque as datas.';
            nome.appendChild(alerta);
          }
          linha.appendChild(nome);
          linha.appendChild(celula(item.quantidade, 'qtd'));
          const tdRem = document.createElement('td'); tdRem.className = 'rem';
          const b = document.createElement('button'); b.type = 'button'; b.className = 'botao pequeno'; b.textContent = 'Remover'; b.dataset.remover = indice;
          tdRem.appendChild(b); linha.appendChild(tdRem);
        });
        lista.appendChild(t);
      }
      json.value = JSON.stringify(itens);
      const n = itens.length, texto = n + (n === 1 ? ' item' : ' itens');
      contagem.textContent = '· ' + texto;
      enviar.querySelector('span').textContent = n ? `Enviar solicitação (${texto})` : 'Enviar solicitação';
      enviar.disabled = !n;
    }
    function ajustarMax() { const o = sel.selectedOptions[0]; if (o) { qtd.max = o.dataset.max; if (+qtd.value > +o.dataset.max) qtd.value = Math.max(1, +o.dataset.max); } }
    sel.addEventListener('change', ajustarMax);
    form.querySelector('.carr-add').addEventListener('click', () => {
      const o = sel.selectedOptions[0];
      if (!o || o.disabled) { aviso('Este item não está disponível.'); return; }
      const max = parseInt(o.dataset.max || '0', 10);
      let q = Math.max(1, parseInt(qtd.value || '1', 10));
      const existente = itens.find(i => i.chave === o.value);
      if (existente) {
        const soma = existente.quantidade + q; existente.quantidade = Math.min(soma, max);
        aviso(soma > max ? `"${o.dataset.nome}": quantidade ajustada ao disponível (${max}).` : `"${o.dataset.nome}": quantidade atualizada para ${existente.quantidade}.`);
      } else {
        if (q > max) { q = max; aviso(`"${o.dataset.nome}": quantidade ajustada ao disponível (${max}).`); } else aviso(`"${o.dataset.nome}" adicionado ao carrinho.`);
        itens.push({ chave: o.value, nome: o.dataset.nome, codigo: o.dataset.codigo || '', quantidade: q });
      }
      qtd.value = 1; desenhar();
    });
    lista.addEventListener('click', e => { const b = e.target.closest('[data-remover]'); if (b) { itens.splice(+b.dataset.remover, 1); desenhar(); } });
    form.addEventListener('submit', e => {
      if (!itens.length) { e.preventDefault(); aviso('Adicione ao menos um item ao carrinho.'); return; }
      if (itens.some(i => i.quantidade > maxDe(i.chave))) { e.preventDefault(); aviso('Há itens acima do disponível. Ajuste o carrinho.'); }
    });

    // Empréstimo: ao trocar as datas, a lista mostra o que está livre no período.
    const url = form.dataset.livresUrl, inicio = form.querySelector('.carr-inicio'), fim = form.querySelector('.carr-fim');
    const periodo = form.querySelector('.carr-periodo'), invalido = form.querySelector('.carr-periodo-invalido');
    function textoData(v) { const [a, m, d] = v.split('-'); return `${d}/${m}/${a}`; }
    async function atualizarPeriodo() {
      if (!url || !inicio.value || !fim.value) return;
      const ruim = fim.value < inicio.value;
      invalido.hidden = !ruim;
      if (ruim) { todas.forEach(o => { o.disabled = true; o.dataset.max = 0; }); periodo.textContent = ''; desenhar(); return; }
      periodo.textContent = '· disponível em ' + (inicio.value === fim.value ? textoData(inicio.value) : textoData(inicio.value) + ' a ' + textoData(fim.value));
      try {
        const r = await fetch(`${url}?inicio=${inicio.value}&fim=${fim.value}`, { credentials: 'same-origin' });
        if (!r.ok) return;
        const livres = await r.json();
        todas.forEach(o => { const n = livres[o.value] || 0; o.dataset.max = n; o.disabled = n <= 0; o.textContent = `${o.dataset.nome} (Disponível no período: ${n})`; });
        if (sel.selectedOptions[0]?.disabled) { const livre = [...sel.options].find(o => !o.disabled); if (livre) livre.selected = true; }
        ajustarMax(); desenhar();
      } catch (e) { }
    }
    const busca = form.querySelector('.carr-busca'), semResultado = form.querySelector('.carr-sem-resultado');
    function filtrarItens() {
      const termo = semAcento(busca.value.trim()), atual = sel.value;
      const achadas = todas.filter(o => !termo || semAcento(o.textContent).includes(termo));
      sel.replaceChildren(...achadas);
      const escolhida = achadas.find(o => o.value === atual && !o.disabled) || achadas.find(o => !o.disabled) || achadas[0];
      if (escolhida) escolhida.selected = true;
      semResultado.hidden = achadas.length > 0;
      ajustarMax();
    }
    busca.addEventListener('input', filtrarItens);
    busca.addEventListener('keydown', e => { if (e.key === 'Enter') { e.preventDefault(); qtd.focus(); } });
    form.querySelector('.carr-add').addEventListener('click', () => { if (busca.value) { busca.value = ''; filtrarItens(); } });
    if (url) { inicio.addEventListener('change', atualizarPeriodo); fim.addEventListener('change', atualizarPeriodo); atualizarPeriodo(); }
    if (sel.selectedOptions[0]?.disabled) { const livre = [...sel.options].find(o => !o.disabled); if (livre) livre.selected = true; }
    ajustarMax(); desenhar();
  });

  // Evita enviar o mesmo formulário duas vezes com clique duplo.
  document.querySelectorAll('form[method=post]').forEach(f => f.addEventListener('submit', e => {
    if (e.defaultPrevented) return;
    setTimeout(() => f.querySelectorAll('button').forEach(b => b.disabled = true), 0);
  }));

  // Abas Fazer pedido / Consultar estoque: troca na hora, sem recarregar (o carrinho continua montado).
  document.querySelectorAll('[data-painel-alvo]').forEach(a => a.addEventListener('click', e => {
    e.preventDefault();
    document.querySelectorAll('[data-painel]').forEach(p => p.hidden = p.dataset.painel !== a.dataset.painelAlvo);
    document.querySelectorAll('[data-painel-alvo]').forEach(o => o.classList.toggle('ativa', o === a));
    history.replaceState(null, '', a.href);
  }));

  // Menu lateral no celular: fecha ao escolher uma tela.
  document.querySelectorAll('.menu a').forEach(a => a.addEventListener('click', () => document.body.classList.remove('menu-aberto')));
})();
"""


app.jinja_loader = DictLoader(TEMPLATES)
app.jinja_env.globals.update(versao_estilo=VERSAO_ESTILO, col=col, hoje_iso=lambda: hoje().isoformat())


@app.route("/app.js")
def script():
    """Programação do navegador, baixada uma vez e guardada (carrega mais rápido)."""
    resposta = Response(JS_SIGAL, mimetype="application/javascript")
    resposta.headers["Cache-Control"] = "public, max-age=604800"
    return resposta


if __name__ == "__main__":
    # Para testar no computador: python app.py  (no Render quem roda é o gunicorn)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
