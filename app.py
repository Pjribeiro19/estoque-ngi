# =============================================================================
# SIGAL - SISTEMA DE GESTÃO DE ALMOXARIFADO NGI CARAJÁS (versão Flask)
# =============================================================================
# Tudo fica neste único arquivo: configuração, banco de dados, rotas e telas
# (as telas são templates HTML guardados em textos, no fim do arquivo).
# As imagens ficam na pasta "static" do repositório:
#   static/favicon.png, static/logo_icmbio.webp,
#   static/login_floresta.webp, static/logos_unidades.webp
#
# Como rodar no Render:
#   Start Command: gunicorn app:app --workers 2 --threads 4 --timeout 120
# Variáveis (as mesmas do SIGAL em Streamlit + SECRET_KEY):
#   POSTGRES_URL, RESEND_API_KEY, RESEND_FROM_EMAIL, BACKUP_EMAILS, SECRET_KEY
#
# ETAPA 1 DA MIGRAÇÃO: login, sessão, troca/recuperação de senha, menu
# lateral, layout e Painel Geral. As outras telas mostram um aviso de
# "em migração" com o link para o SIGAL atual até chegarem as próximas etapas.
# =============================================================================

import os
import re
import html
import time
import uuid
import hmac
import base64
import hashlib
import secrets
import threading
from datetime import datetime, timedelta
from functools import wraps
from zoneinfo import ZoneInfo

import psycopg2
import psycopg2.extensions
from psycopg2.extras import RealDictCursor
from psycopg2.pool import ThreadedConnectionPool
import requests
from flask import (Flask, g, request, redirect, url_for, render_template, session,
                   flash, Response)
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
VERSAO_ESTILO = "1"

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
    if request.endpoint in ("static", "estilo"):
        return
    garantir_banco()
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
    if g.get("usuario"):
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
        return int(consultar_um("SELECT COUNT(*) AS total FROM solicitacoes_almoxarifado WHERE status = 'PENDENTE';")["total"])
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
        "pendentes": contar_pendentes() if usuario["admin"] else 0,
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
    return valor.strftime("%d/%m/%Y") if valor else "-"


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
    "warning": '<path d="m10.3 4-8 14a2 2 0 0 0 1.7 3h16a2 2 0 0 0 1.7-3l-8-14a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 4h.01"/>',
    "info": '<circle cx="12" cy="12" r="9"/><path d="M12 11v6M12 7.5v.5"/>',
    "key": '<circle cx="8" cy="15" r="4"/><path d="m11 12 9-9M17 6l3 3M15 8l2 2"/>',
    "lock": '<rect x="5" y="10" width="14" height="11" rx="2"/><path d="M8 10V7a4 4 0 0 1 8 0v3"/>',
    "relogio": '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>',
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
                           titulo="Painel Geral")


# =============================================================================
# TELAS QUE CHEGAM NAS PRÓXIMAS ETAPAS
# =============================================================================
# Enquanto não são migradas, mostram um aviso com o link para o SIGAL atual.
# (rota, endereço, título, subtítulo, só admin?, quem mais pode ver)
TELAS_EM_MIGRACAO = [
    ("materiais", "/materiais", "Materiais Disponíveis", "Catálogo e solicitação de materiais do almoxarifado", False, None),
    ("emprestimos", "/emprestimos", "Empréstimo de Material", "Catálogo, reservas, saídas e devoluções de empréstimos", False, None),
    ("brigada", "/brigada", "Materiais Brigada", "Estoque exclusivo da Brigada", False, "BRIGADA"),
    ("pesquisa", "/pesquisa", "Materiais Pesquisa", "Estoque exclusivo da Pesquisa", False, "COLMOP"),
    ("livros", "/livros", "Livros e Produtos", "Acervo de livros e produtos", False, None),
    ("movimentacao", "/movimentacao", "Movimentação de Estoque", "Entradas, saídas, devoluções e histórico", True, None),
    ("solicitacoes", "/solicitacoes", "Solicitações", "Pedidos pendentes e histórico de decisões", True, None),
    ("relatorios", "/relatorios", "Relatórios", "Indicadores, gráficos e exportações", True, None),
    ("minhas_solicitacoes", "/minhas-solicitacoes", "Minhas Solicitações", "Seus pedidos e a situação de cada um", False, None),
    ("cad_produtos", "/cadastros/produtos", "Cadastro de Produtos", "Novos materiais, edição e exclusão", True, None),
    ("cad_categorias", "/cadastros/categorias", "Cadastro de Categorias", "Categorias dos estoques", True, None),
    ("cad_coordenacoes", "/cadastros/coordenacoes", "Cadastro de Coordenações", "Siglas e nomes das coordenações", True, None),
    ("cad_usuarios", "/cadastros/usuarios", "Cadastro de Usuários", "Acessos, perfis e senhas", True, None),
]


def criar_tela_em_migracao(titulo, subtitulo, somente_admin, coordenacao_exigida):
    @login_obrigatorio(somente_admin=somente_admin)
    def tela():
        usuario = usuario_atual()
        if coordenacao_exigida and not usuario["admin"] and usuario["coordenacao_normalizada"] != coordenacao_exigida:
            flash("Você não tem acesso a essa tela.", "erro")
            return redirect(url_for("inicio"))
        return render_template("em_migracao.html", titulo=titulo, subtitulo=subtitulo)
    return tela


for _rota, _endereco, _titulo, _subtitulo, _admin, _coord in TELAS_EM_MIGRACAO:
    app.add_url_rule(_endereco, _rota, criar_tela_em_migracao(_titulo, _subtitulo, _admin, _coord))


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
          {% if rota == 'solicitacoes' and pendentes %}<span class="badge">{{ pendentes }}</span>{% endif %}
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
  <div class="indicador">
    <div class="indicador-icone {{ alerta }}" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="m10.3 4-8 14a2 2 0 0 0 1.7 3h16a2 2 0 0 0 1.7-3l-8-14a2 2 0 0 0-3.4 0Z"/><path d="M12 9v4m0 4h.01"/></svg></div>
    <div><div class="indicador-rotulo">Produtos esgotados</div><div class="indicador-valor {{ alerta }}">{{ indicadores.esgotados|numero }}</div></div>
  </div>
  <div class="indicador">
    <div class="indicador-icone mov" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round"><path d="M7 20V4m-5 5 5-5 5 5M17 4v16m-5-5 5 5 5-5"/></svg></div>
    <div><div class="indicador-rotulo">Movimentações realizadas</div><div class="indicador-valor">{{ indicadores.movimentacoes|numero }}</div></div>
  </div>
</div>

<section class="cartao">
  <div class="cartao-titulo"><h2>Controle de estoque</h2><p>Consulte os materiais cadastrados</p></div>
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
        <tr class="{{ 'zerado' if p.quantidade|int == 0 }}" data-busca="{{ (p.codigo ~ ' ' ~ p.item)|lower }}" data-categoria="{{ p.categoria or '' }}">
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
  function semAcento(t) { return t.normalize('NFD').replace(/[̀-ͯ]/g, '').toLowerCase(); }
  linhas.forEach(l => l.dataset.buscaLimpa = semAcento(l.dataset.busca));
  function filtrar() {
    const termo = semAcento(busca.value.trim()), cat = categoria.value;
    let visiveis = 0;
    linhas.forEach(l => {
      const ok = (!termo || l.dataset.buscaLimpa.includes(termo)) && (!cat || l.dataset.categoria === cat);
      l.hidden = !ok; if (ok) visiveis++;
    });
    contador.textContent = visiveis + (visiveis === 1 ? ' material' : ' materiais');
    semResultado.hidden = visiveis > 0;
  }
  busca.addEventListener('input', filtrar);
  categoria.addEventListener('change', filtrar);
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

# ---------- Tela em migração ----------
TEMPLATES["em_migracao.html"] = r"""{% extends "layout.html" %}
{% block conteudo %}
<div class="cabecalho"><h1>{{ titulo }}</h1><p>{{ subtitulo }}</p></div>
<section class="cartao em-breve">
  <div class="selo">{{ icone('relogio') }}</div>
  <h2>Esta tela está sendo migrada</h2>
  <p>Ela chega nas próximas etapas da nova versão do SIGAL. Enquanto isso, continue usando esta função no sistema atual.</p>
  <a class="botao primario" href="{{ url_sigal_atual }}" target="_blank" rel="noopener">{{ icone('open_in_new') }}Abrir no SIGAL atual</a>
</section>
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

app.jinja_loader = DictLoader(TEMPLATES)
app.jinja_env.globals["versao_estilo"] = VERSAO_ESTILO


if __name__ == "__main__":
    # Para testar no computador: python app.py  (no Render quem roda é o gunicorn)
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", "5000")), debug=False)
