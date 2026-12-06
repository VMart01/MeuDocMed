import os
import uuid
import logging
import secrets
from datetime import datetime, timedelta
from functools import wraps
from io import BytesIO

from flask import (
    Flask, render_template, request, redirect,
    url_for, session, flash, send_from_directory, abort, g,
    make_response
)
from werkzeug.utils import secure_filename
from werkzeug.security import generate_password_hash, check_password_hash
from itsdangerous import URLSafeTimedSerializer, BadSignature, SignatureExpired

# ── Configuration ──────────────────────────────────────────────────────────────

BASE_DIR      = os.path.dirname(os.path.abspath(__file__))
UPLOAD_FOLDER = os.path.join(BASE_DIR, 'uploads')
DATABASE_URL  = os.environ.get('DATABASE_URL')
USE_POSTGRES  = DATABASE_URL is not None

ALLOWED_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp',
                      'doc', 'docx', 'xls', 'xlsx', 'txt', 'zip'}
MAX_FILE_MB        = 16
ALLOWED_CATEGORIES = [
    'Exame Laboratorial', 'Exame de Imagem', 'Relatório Médico',
    'Receita', 'Laudo', 'Vacina', 'Internação', 'Cirurgia', 'Outro'
]
VIAS_ADMINISTRACAO = [
    'Oral', 'Sublingual', 'Tópica', 'Inalatória', 'Endovenosa',
    'Intramuscular', 'Subcutânea', 'Ocular', 'Nasal', 'Outra'
]
DURACOES_ACESSO = [10, 30, 60, 120]  # minutos disponíveis para seleção

# ── Modo demonstração ──────────────────────────────────────────────────────────
# Ative com a variável de ambiente DEMO_MODE=true (ver LEIAME no chat/README).
# Em modo demo: contas fictícias, uploads pequenos, sem cadastro real, sem e-mail,
# sem Cloudinary, e os dados são restaurados periodicamente.
DEMO_MODE        = os.environ.get('DEMO_MODE', '').strip().lower() in ('1', 'true', 'yes', 'sim')
DEMO_RESET_HOURS = float(os.environ.get('DEMO_RESET_HOURS', 6))
DEMO_MAX_DOCS    = 12
DEMO_CPF         = '52998224725'      # CPF de teste válido (fictício)
DEMO_SENHA       = 'demo1234'
DEMO_REGISTRO    = 'CRM/RJ-123456'    # registro fictício
if DEMO_MODE:
    ALLOWED_EXTENSIONS = {'pdf', 'png', 'jpg', 'jpeg'}
    MAX_FILE_MB        = 2

os.makedirs(UPLOAD_FOLDER, exist_ok=True)

app = Flask(__name__)
_secret_key = os.environ.get('SECRET_KEY')
if not _secret_key:
    if os.environ.get('RENDER') or os.environ.get('DYNO'):
        # Production environment without SECRET_KEY — sessions will break across restarts.
        logging.critical('SECRET_KEY not set in production! Sessions will be invalidated on every restart.')
    _secret_key = 'dev-insecure-key-change-me'
app.secret_key = _secret_key
app.config['UPLOAD_FOLDER']      = UPLOAD_FOLDER
app.config['MAX_CONTENT_LENGTH'] = MAX_FILE_MB * 1024 * 1024

logging.basicConfig(level=logging.INFO,
                    format='%(asctime)s %(levelname)s %(message)s')
logger = logging.getLogger(__name__)

# ── Cloud Storage (Cloudinary) ─────────────────────────────────────────────────
# Configure CLOUDINARY_URL no Render para ativar armazenamento persistente.
# Formato: cloudinary://api_key:api_secret@cloud_name
# Se não configurado, arquivos são salvos em disco local (uploads/).

CLOUDINARY_URL = os.environ.get('CLOUDINARY_URL')
USE_CLOUDINARY = False
if CLOUDINARY_URL and not DEMO_MODE:
    try:
        import cloudinary
        import cloudinary.uploader
        cloudinary.config(cloudinary_url=CLOUDINARY_URL)
        USE_CLOUDINARY = True
        logger.info('Cloudinary configurado — armazenamento em nuvem ativo.')
    except ImportError:
        logger.warning('cloudinary não instalado; usando armazenamento local.')

# ── Email (Flask-Mail) ─────────────────────────────────────────────────────────
# Configure MAIL_USERNAME e MAIL_PASSWORD no Render para ativar e-mails.
# Para Gmail: gere uma "Senha de app" em myaccount.google.com > Segurança.

app.config['MAIL_SERVER']         = os.environ.get('MAIL_SERVER',  'smtp.gmail.com')
app.config['MAIL_PORT']           = int(os.environ.get('MAIL_PORT', 587))
app.config['MAIL_USE_TLS']        = os.environ.get('MAIL_USE_TLS', 'true').lower() == 'true'
app.config['MAIL_USERNAME']       = os.environ.get('MAIL_USERNAME')
app.config['MAIL_PASSWORD']       = os.environ.get('MAIL_PASSWORD')
app.config['MAIL_DEFAULT_SENDER'] = os.environ.get('MAIL_USERNAME', 'noreply@meudocmed.app')

USE_MAIL = False
if os.environ.get('MAIL_USERNAME') and os.environ.get('MAIL_PASSWORD') and not DEMO_MODE:
    try:
        from flask_mail import Mail, Message as MailMessage
        mail = Mail(app)
        USE_MAIL = True
        logger.info('Flask-Mail configurado — envio de e-mails ativo.')
    except ImportError:
        logger.warning('flask-mail não instalado; recuperação de senha por e-mail desativada.')

# ── MIME type validation ───────────────────────────────────────────────────────

try:
    import filetype as _filetype
    HAS_FILETYPE = True
except ImportError:
    HAS_FILETYPE = False

ALLOWED_MIMES = {
    'application/pdf',
    'image/jpeg', 'image/png', 'image/gif', 'image/webp', 'image/bmp',
    'application/msword',
    'application/vnd.openxmlformats-officedocument.wordprocessingml.document',
    'application/vnd.ms-excel',
    'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
    'application/zip',
}

def validate_mime_type(file_path):
    """Valida o tipo real do arquivo pela assinatura de bytes (magic number)."""
    if not HAS_FILETYPE:
        return True  # Pula validação se biblioteca não disponível
    kind = _filetype.guess(file_path)
    if kind is None:
        ext = file_path.rsplit('.', 1)[-1].lower() if '.' in file_path else ''
        return ext in {'txt', 'zip'}
    return kind.mime in ALLOWED_MIMES

# ── Database helpers ───────────────────────────────────────────────────────────

def get_db():
    if 'db' not in g:
        if USE_POSTGRES:
            import psycopg2
            import psycopg2.extras
            url = DATABASE_URL
            if url.startswith('postgres://'):
                url = url.replace('postgres://', 'postgresql://', 1)
            g.db = psycopg2.connect(url)
            g.db.autocommit = False
        else:
            import sqlite3
            db_path = os.path.join(BASE_DIR, 'meudocmed.db')
            g.db = sqlite3.connect(db_path, detect_types=sqlite3.PARSE_DECLTYPES)
            # Linhas como dict (igual ao RealDictCursor do PostgreSQL), para que
            # row['campo'] e row.get('campo') funcionem nos dois bancos.
            g.db.row_factory = lambda cur, row: {d[0]: v for d, v in zip(cur.description, row)}
            g.db.execute("PRAGMA foreign_keys = ON")
    return g.db

def db_execute(query, params=()):
    db = get_db()
    if USE_POSTGRES:
        import psycopg2.extras
        query = query.replace('?', '%s')
        cur = db.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(query, params)
        return cur
    else:
        return db.execute(query, params)

def db_commit():
    get_db().commit()

@app.teardown_appcontext
def close_db(exc=None):
    db = g.pop('db', None)
    if db:
        db.close()

def init_db():
    db = get_db()
    if USE_POSTGRES:
        cur = db.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS pacientes (
                id          SERIAL PRIMARY KEY,
                nome        TEXT    NOT NULL,
                nascimento  TEXT    NOT NULL,
                cpf         TEXT    NOT NULL UNIQUE,
                sus         TEXT,
                telefone    TEXT,
                email       TEXT,
                observacoes TEXT,
                senha_hash  TEXT    NOT NULL,
                criado_em   TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profissionais (
                id                SERIAL PRIMARY KEY,
                nome              TEXT    NOT NULL,
                tipo_profissional TEXT    NOT NULL DEFAULT 'outro',
                registro          TEXT    NOT NULL UNIQUE,
                cpf               TEXT,
                especialidade     TEXT,
                email             TEXT,
                senha_hash        TEXT    NOT NULL,
                criado_em         TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS documentos (
                id              SERIAL PRIMARY KEY,
                paciente_id     INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                nome            TEXT    NOT NULL,
                categoria       TEXT    NOT NULL DEFAULT 'Outro',
                arquivo         TEXT    NOT NULL,
                arquivo_url     TEXT,
                mime_type       TEXT,
                tamanho_kb      INTEGER,
                data_upload     TEXT    NOT NULL,
                observacao      TEXT,
                enviado_por     TEXT    NOT NULL DEFAULT 'paciente',
                profissional_id INTEGER REFERENCES profissionais(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS acessos (
                id               SERIAL PRIMARY KEY,
                paciente_id      INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                tipo             TEXT    NOT NULL,
                descricao        TEXT,
                ip               TEXT,
                momento          TEXT    NOT NULL,
                ator             TEXT    NOT NULL DEFAULT 'paciente',
                profissional_id  INTEGER REFERENCES profissionais(id) ON DELETE SET NULL,
                profissional_nome TEXT
            );
            CREATE TABLE IF NOT EXISTS acessos_autorizados (
                id              SERIAL PRIMARY KEY,
                paciente_id     INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                profissional_id INTEGER NOT NULL REFERENCES profissionais(id) ON DELETE CASCADE,
                status          TEXT    NOT NULL DEFAULT 'pendente',
                metodo          TEXT    NOT NULL DEFAULT 'aprovacao',
                duracao_minutos INTEGER NOT NULL DEFAULT 10,
                criado_em       TEXT    NOT NULL,
                expira_em       TEXT,
                respondido_em   TEXT,
                UNIQUE(paciente_id, profissional_id, status)
            );
            CREATE TABLE IF NOT EXISTS medicamentos (
                id            SERIAL PRIMARY KEY,
                paciente_id   INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                nome          TEXT    NOT NULL,
                dose          TEXT,
                frequencia    TEXT,
                via           TEXT,
                inicio        TEXT,
                fim           TEXT,
                prescrito_por TEXT,
                observacoes   TEXT,
                ativo         INTEGER NOT NULL DEFAULT 1,
                criado_em     TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS links_compartilhamento (
                id           SERIAL PRIMARY KEY,
                paciente_id  INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                token        TEXT    NOT NULL UNIQUE,
                descricao    TEXT,
                expira_em    TEXT    NOT NULL,
                acessado_em  TEXT,
                criado_em    TEXT    NOT NULL,
                ativo        INTEGER NOT NULL DEFAULT 1
            );
        """)
        db.commit()
        # ── Migrations ─────────────────────────────────────────────────────────
        migrations = [
            "ALTER TABLE documentos ADD COLUMN IF NOT EXISTS enviado_por TEXT NOT NULL DEFAULT 'paciente'",
            "ALTER TABLE documentos ADD COLUMN IF NOT EXISTS profissional_id INTEGER",
            "ALTER TABLE documentos ADD COLUMN IF NOT EXISTS arquivo_url TEXT",
            "ALTER TABLE acessos ADD COLUMN IF NOT EXISTS ator TEXT NOT NULL DEFAULT 'paciente'",
            "ALTER TABLE acessos ADD COLUMN IF NOT EXISTS profissional_id INTEGER",
            "ALTER TABLE acessos ADD COLUMN IF NOT EXISTS profissional_nome TEXT",
            "ALTER TABLE profissionais DROP CONSTRAINT IF EXISTS profissionais_email_key",
            "ALTER TABLE profissionais ADD COLUMN IF NOT EXISTS tipo_profissional TEXT NOT NULL DEFAULT 'outro'",
            "ALTER TABLE profissionais ADD COLUMN IF NOT EXISTS cpf TEXT",
            "ALTER TABLE acessos_autorizados ADD COLUMN IF NOT EXISTS duracao_minutos INTEGER NOT NULL DEFAULT 10",
            "ALTER TABLE acessos_autorizados ADD COLUMN IF NOT EXISTS permite_download BOOLEAN NOT NULL DEFAULT FALSE",
            # Fix: a UNIQUE(paciente_id, profissional_id, status) impede múltiplos 'expirado'.
            # Substitui pela constraint por um índice parcial que só cobre linhas ativas.
            "ALTER TABLE acessos_autorizados DROP CONSTRAINT IF EXISTS acessos_autorizados_paciente_id_profissional_id_status_key",
            "CREATE UNIQUE INDEX IF NOT EXISTS idx_aa_ativo ON acessos_autorizados (paciente_id, profissional_id) WHERE status IN ('pendente', 'aprovado')",
            """CREATE TABLE IF NOT EXISTS acessos_autorizados (
                id              SERIAL PRIMARY KEY,
                paciente_id     INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                profissional_id INTEGER NOT NULL REFERENCES profissionais(id) ON DELETE CASCADE,
                status          TEXT    NOT NULL DEFAULT 'pendente',
                metodo          TEXT    NOT NULL DEFAULT 'aprovacao',
                duracao_minutos INTEGER NOT NULL DEFAULT 10,
                criado_em       TEXT    NOT NULL,
                expira_em       TEXT,
                respondido_em   TEXT,
                UNIQUE(paciente_id, profissional_id, status)
            )""",
            """CREATE TABLE IF NOT EXISTS medicamentos (
                id            SERIAL PRIMARY KEY,
                paciente_id   INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                nome          TEXT    NOT NULL,
                dose          TEXT,
                frequencia    TEXT,
                via           TEXT,
                inicio        TEXT,
                fim           TEXT,
                prescrito_por TEXT,
                observacoes   TEXT,
                ativo         INTEGER NOT NULL DEFAULT 1,
                criado_em     TEXT    NOT NULL
            )""",
            """CREATE TABLE IF NOT EXISTS links_compartilhamento (
                id           SERIAL PRIMARY KEY,
                paciente_id  INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                token        TEXT    NOT NULL UNIQUE,
                descricao    TEXT,
                expira_em    TEXT    NOT NULL,
                acessado_em  TEXT,
                criado_em    TEXT    NOT NULL,
                ativo        INTEGER NOT NULL DEFAULT 1
            )""",
        ]
        for m in migrations:
            try:
                cur.execute(m)
                db.commit()
            except Exception:
                db.rollback()
    else:
        db.executescript("""
            CREATE TABLE IF NOT EXISTS pacientes (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                nome        TEXT    NOT NULL,
                nascimento  TEXT    NOT NULL,
                cpf         TEXT    NOT NULL UNIQUE,
                sus         TEXT,
                telefone    TEXT,
                email       TEXT,
                observacoes TEXT,
                senha_hash  TEXT    NOT NULL,
                criado_em   TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS profissionais (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                nome              TEXT    NOT NULL,
                tipo_profissional TEXT    NOT NULL DEFAULT 'outro',
                registro          TEXT    NOT NULL UNIQUE,
                cpf               TEXT,
                especialidade     TEXT,
                email             TEXT,
                senha_hash        TEXT    NOT NULL,
                criado_em         TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS documentos (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id     INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                nome            TEXT    NOT NULL,
                categoria       TEXT    NOT NULL DEFAULT 'Outro',
                arquivo         TEXT    NOT NULL,
                arquivo_url     TEXT,
                mime_type       TEXT,
                tamanho_kb      INTEGER,
                data_upload     TEXT    NOT NULL,
                observacao      TEXT,
                enviado_por     TEXT    NOT NULL DEFAULT 'paciente',
                profissional_id INTEGER REFERENCES profissionais(id) ON DELETE SET NULL
            );
            CREATE TABLE IF NOT EXISTS acessos (
                id               INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id      INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                tipo             TEXT    NOT NULL,
                descricao        TEXT,
                ip               TEXT,
                momento          TEXT    NOT NULL,
                ator             TEXT    NOT NULL DEFAULT 'paciente',
                profissional_id  INTEGER REFERENCES profissionais(id) ON DELETE SET NULL,
                profissional_nome TEXT
            );
            CREATE TABLE IF NOT EXISTS acessos_autorizados (
                id              INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id     INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                profissional_id INTEGER NOT NULL REFERENCES profissionais(id) ON DELETE CASCADE,
                status          TEXT    NOT NULL DEFAULT 'pendente',
                metodo          TEXT    NOT NULL DEFAULT 'aprovacao',
                duracao_minutos INTEGER NOT NULL DEFAULT 10,
                criado_em       TEXT    NOT NULL,
                expira_em       TEXT,
                respondido_em   TEXT,
                UNIQUE(paciente_id, profissional_id, status)
            );
            CREATE TABLE IF NOT EXISTS medicamentos (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id   INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                nome          TEXT    NOT NULL,
                dose          TEXT,
                frequencia    TEXT,
                via           TEXT,
                inicio        TEXT,
                fim           TEXT,
                prescrito_por TEXT,
                observacoes   TEXT,
                ativo         INTEGER NOT NULL DEFAULT 1,
                criado_em     TEXT    NOT NULL
            );
            CREATE TABLE IF NOT EXISTS links_compartilhamento (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                paciente_id  INTEGER NOT NULL REFERENCES pacientes(id) ON DELETE CASCADE,
                token        TEXT    NOT NULL UNIQUE,
                descricao    TEXT,
                expira_em    TEXT    NOT NULL,
                acessado_em  TEXT,
                criado_em    TEXT    NOT NULL,
                ativo        INTEGER NOT NULL DEFAULT 1
            );
        """)
        db.commit()
        # SQLite migrations (não suporta ADD COLUMN IF NOT EXISTS)
        sqlite_migrations = [
            "ALTER TABLE documentos ADD COLUMN arquivo_url TEXT",
            "ALTER TABLE acessos_autorizados ADD COLUMN duracao_minutos INTEGER NOT NULL DEFAULT 10",
            "ALTER TABLE acessos_autorizados ADD COLUMN permite_download INTEGER NOT NULL DEFAULT 0",
        ]
        for m in sqlite_migrations:
            try:
                db.execute(m)
                db.commit()
            except Exception:
                pass

# ── Utility helpers ────────────────────────────────────────────────────────────

def fetchall(cur):
    return cur.fetchall()

def fetchone(cur):
    return cur.fetchone()

def lastrowid(cur):
    if USE_POSTGRES:
        return cur.fetchone()['id']
    return cur.lastrowid

def allowed_file(filename):
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS

def validar_cpf(cpf: str) -> bool:
    """Valida CPF pelo algoritmo dos dígitos verificadores."""
    cpf = ''.join(filter(str.isdigit, cpf))
    if len(cpf) != 11 or cpf == cpf[0] * 11:
        return False
    soma = sum(int(cpf[i]) * (10 - i) for i in range(9))
    d1 = (soma * 10 % 11) % 10
    if d1 != int(cpf[9]):
        return False
    soma = sum(int(cpf[i]) * (11 - i) for i in range(10))
    d2 = (soma * 10 % 11) % 10
    return d2 == int(cpf[10])

def validar_registro_profissional(registro: str) -> bool:
    import re
    UFS_VALIDAS = {
        'AC','AL','AP','AM','BA','CE','DF','ES','GO','MA','MT','MS',
        'MG','PA','PB','PR','PE','PI','RJ','RN','RS','RO','RR','SC',
        'SP','SE','TO'
    }
    registro = registro.strip().upper()
    padrao = re.compile(
        r'^(CRM|COREN|CRO|CRF|CREFITO)'
        r'[\/\-]([A-Z]{2})[\/\-](\d{4,9})$'
    )
    m = padrao.match(registro)
    if not m:
        return False
    return m.group(2) in UFS_VALIDAS

TIPOS_PROFISSIONAL = [
    ('medico',         'Médico',                          True,  'CRM'),
    ('enfermeiro',     'Enfermeiro',                      True,  'COREN'),
    ('dentista',       'Dentista (Cirurgião-Dentista)',    True,  'CRO'),
    ('farmaceutico',   'Farmacêutico',                    True,  'CRF'),
    ('fisioterapeuta', 'Fisioterapeuta',                   True,  'CREFITO'),
    ('acs',            'Agente Comunitário de Saúde',      False, None),
]
TIPOS_COM_REGISTRO = {t[0] for t in TIPOS_PROFISSIONAL if t[2]}

def now_str():
    return datetime.now().strftime('%d/%m/%Y %H:%M')

def now_iso():
    return datetime.now().strftime('%Y-%m-%d %H:%M:%S')

def log_acesso(paciente_id, tipo, descricao='', ator='paciente',
               profissional_id=None, profissional_nome=None):
    db_execute(
        """INSERT INTO acessos
           (paciente_id, tipo, descricao, ip, momento,
            ator, profissional_id, profissional_nome)
           VALUES (?,?,?,?,?,?,?,?)""",
        (paciente_id, tipo, descricao,
         request.remote_addr, now_str(),
         ator, profissional_id, profissional_nome)
    )
    db_commit()

def formatar_tamanho(kb):
    if kb is None:
        return '—'
    if kb < 1024:
        return f'{kb} KB'
    return f'{kb/1024:.1f} MB'

app.jinja_env.filters['formatar_tamanho'] = formatar_tamanho

@app.context_processor
def inject_globals():
    return dict(
        tipos_profissional=TIPOS_PROFISSIONAL,
        acesso_duracao=ACESSO_DURACAO_MINUTOS,
        duracoes_acesso=DURACOES_ACESSO,
        use_cloudinary=USE_CLOUDINARY,
        demo_mode=DEMO_MODE,
    )

# ── File storage helpers ───────────────────────────────────────────────────────

_IMAGE_EXTS = {'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp'}

def _cloudinary_resource_type(ext):
    ext = ext.lower()
    if ext in _IMAGE_EXTS or ext == 'pdf':
        return 'image'
    return 'raw'

def save_uploaded_file(file_obj, ext):
    """
    Salva arquivo enviado no Cloudinary ou disco local.
    Retorna (nome_arquivo, arquivo_url).
    nome_arquivo = UUID filename (sempre salvo no BD).
    arquivo_url  = URL completa Cloudinary ou None (local).
    """
    nome_uuid = f"{uuid.uuid4().hex}.{ext}"
    if USE_CLOUDINARY:
        resource_type = _cloudinary_resource_type(ext)
        public_id = f"meudocmed/{nome_uuid.rsplit('.', 1)[0]}"
        result = cloudinary.uploader.upload(
            file_obj,
            public_id=public_id,
            resource_type=resource_type,
            use_filename=False,
            unique_filename=False,
        )
        return nome_uuid, result.get('secure_url')
    else:
        caminho = os.path.join(app.config['UPLOAD_FOLDER'], nome_uuid)
        file_obj.save(caminho)
        return nome_uuid, None

def delete_stored_file(nome_arquivo, arquivo_url=None):
    """Remove arquivo do Cloudinary ou disco local."""
    if USE_CLOUDINARY and arquivo_url:
        try:
            ext = nome_arquivo.rsplit('.', 1)[-1].lower() if '.' in nome_arquivo else ''
            resource_type = _cloudinary_resource_type(ext)
            public_id = f"meudocmed/{nome_arquivo.rsplit('.', 1)[0]}"
            cloudinary.uploader.destroy(public_id, resource_type=resource_type)
        except Exception as e:
            logger.warning(f'Falha ao remover do Cloudinary: {e}')
    else:
        try:
            caminho = os.path.join(app.config['UPLOAD_FOLDER'], nome_arquivo)
            if os.path.exists(caminho):
                os.remove(caminho)
        except OSError as e:
            logger.warning(f'Falha ao remover arquivo local: {e}')

_INLINE_EXTS = {'pdf', 'png', 'jpg', 'jpeg', 'gif', 'bmp', 'webp'}

def serve_document(doc, inline=False, allow_download=True):
    """
    Serve documento.
    - inline=True ou allow_download=False → força fl_inline no Cloudinary
      (browser exibe em vez de baixar automaticamente).
    - allow_download=True → entrega normal (redirect para URL).
    Nota: o proxy server-side foi removido pois URLs Cloudinary com entrega
    autenticada retornam 401 para requisições server-side.
    """
    ext  = (doc.get('arquivo') or '').rsplit('.', 1)[-1].lower()
    force_inline = inline or not allow_download or ext in _INLINE_EXTS

    if doc.get('arquivo_url'):
        url = doc['arquivo_url']
        if force_inline:
            # PDFs e imagens ficam em /image/upload/ no Cloudinary
            if '/image/upload/' in url:
                # fl_inline faz o browser exibir em vez de baixar
                if 'fl_inline' not in url:
                    url = url.replace('/image/upload/', '/image/upload/fl_inline/', 1)
            # Arquivos raw ficam em /raw/upload/ — não suportam fl_inline, redireciona direto
        return redirect(url)

    # Arquivo local (desenvolvimento sem Cloudinary)
    disposition = 'inline' if force_inline else 'attachment'
    nome = doc.get('nome', 'documento')
    resp = make_response(send_from_directory(app.config['UPLOAD_FOLDER'], doc['arquivo']))
    resp.headers['Content-Disposition'] = f'{disposition}; filename="{nome}"'
    return resp

# ── CSRF Protection ───────────────────────────────────────────────────────────

def get_csrf_token():
    """Return (creating if needed) a per-session CSRF token."""
    if '_csrf_token' not in session:
        session['_csrf_token'] = secrets.token_hex(32)
    return session['_csrf_token']

# Expose to all Jinja2 templates as csrf_token()
app.jinja_env.globals['csrf_token'] = get_csrf_token

_CSRF_EXEMPT = set()  # route names exempted from CSRF check (none so far)

@app.before_request
def csrf_protect():
    if request.method == 'POST':
        token = session.get('_csrf_token')
        form_token = (
            request.form.get('_csrf_token') or
            request.headers.get('X-CSRF-Token')
        )
        if not token or not form_token or not secrets.compare_digest(token, form_token):
            logger.warning(f'CSRF check failed for {request.endpoint} — {request.remote_addr}')
            abort(403)

# ── Token helpers (recuperação de senha e compartilhamento) ───────────────────

_serializer = None

def _get_serializer():
    global _serializer
    if _serializer is None:
        _serializer = URLSafeTimedSerializer(app.secret_key)
    return _serializer

def gerar_token_recuperacao(cpf):
    return _get_serializer().dumps(cpf, salt='recuperacao-senha')

def verificar_token_recuperacao(token, max_age=1800):  # 30 min
    try:
        return _get_serializer().loads(token, salt='recuperacao-senha', max_age=max_age)
    except (BadSignature, SignatureExpired):
        return None

def gerar_token_compartilhamento():
    return secrets.token_urlsafe(32)

# ── Access authorization helpers ───────────────────────────────────────────────

ACESSO_DURACAO_MINUTOS = 10  # padrão; profissional pode escolher outro

def acesso_expira_em(duracao_minutos=ACESSO_DURACAO_MINUTOS):
    return (datetime.now() + timedelta(minutes=duracao_minutos)).strftime('%Y-%m-%d %H:%M:%S')

def acesso_valido(paciente_id, profissional_id):
    agora = now_iso()
    row = fetchone(db_execute(
        """SELECT id FROM acessos_autorizados
           WHERE paciente_id = ? AND profissional_id = ?
             AND status = 'aprovado' AND expira_em > ?""",
        (paciente_id, profissional_id, agora)
    ))
    return row is not None

def acesso_autorizado_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        pid     = kwargs.get('pid')
        prof_id = session.get('profissional_id')
        if not acesso_valido(pid, prof_id):
            flash('Acesso não autorizado ou expirado. Solicite autorização ao paciente.', 'warning')
            return redirect(url_for('solicitar_acesso', pid=pid))
        return f(*args, **kwargs)
    return decorated

# ── Auth decorators ────────────────────────────────────────────────────────────

def paciente_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'paciente_id' not in session:
            flash('Faça login como paciente para continuar.', 'warning')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated

def profissional_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if 'profissional_id' not in session:
            flash('Faça login como profissional de saúde para continuar.', 'warning')
            return redirect(url_for('index'))
        return f(*args, **kwargs)
    return decorated

def owner_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        pid = kwargs.get('pid')
        if session.get('paciente_id') != pid:
            abort(403)
        return f(*args, **kwargs)
    return decorated

def any_login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        pid      = kwargs.get('pid')
        is_owner = session.get('paciente_id') == pid
        is_prof  = 'profissional_id' in session
        if not is_owner and not is_prof:
            abort(403)
        return f(*args, **kwargs)
    return decorated

# ── Homepage ───────────────────────────────────────────────────────────────────

@app.route('/')
def index():
    stats = fetchone(db_execute("SELECT COUNT(*) as total_pacientes FROM pacientes"))
    docs  = fetchone(db_execute("SELECT COUNT(*) as total_docs FROM documentos"))
    total_pacientes = stats['total_pacientes'] if stats else 0
    total_docs      = docs['total_docs']       if docs  else 0
    return render_template('index.html',
                           total_pacientes=total_pacientes,
                           total_docs=total_docs)

# ── Patient registration & login ───────────────────────────────────────────────

@app.route('/cadastro', methods=['GET', 'POST'])
def cadastro():
    if request.method == 'POST':
        nome        = request.form.get('nome', '').strip()
        nascimento  = request.form.get('nascimento', '').strip()
        cpf         = request.form.get('cpf', '').strip().replace('.','').replace('-','')
        sus         = request.form.get('sus', '').strip()
        telefone    = request.form.get('telefone', '').strip()
        email       = request.form.get('email', '').strip()
        observacoes = request.form.get('observacoes', '').strip()
        senha       = request.form.get('senha', '')
        confirmar   = request.form.get('confirmar', '')

        erros = []
        if not nome:                     erros.append('Nome é obrigatório.')
        if not nascimento:               erros.append('Data de nascimento é obrigatória.')
        if not cpf or len(cpf) != 11:   erros.append('CPF inválido (11 dígitos, somente números).')
        elif not validar_cpf(cpf):      erros.append('CPF inválido (dígitos verificadores incorretos).')
        if not senha:                    erros.append('Senha é obrigatória.')
        elif senha != confirmar:         erros.append('As senhas não coincidem.')
        elif len(senha) < 6:             erros.append('Senha deve ter ao menos 6 caracteres.')
        if fetchone(db_execute("SELECT id FROM pacientes WHERE cpf = ?", (cpf,))):
            erros.append('CPF já cadastrado.')

        if erros:
            for e in erros:
                flash(e, 'danger')
            return render_template('cadastro.html', form=request.form)

        senha_hash = generate_password_hash(senha)
        db_execute(
            """INSERT INTO pacientes
               (nome, nascimento, cpf, sus, telefone, email, observacoes, senha_hash, criado_em)
               VALUES (?,?,?,?,?,?,?,?,?)""",
            (nome, nascimento, cpf, sus, telefone, email, observacoes,
             senha_hash, now_str())
        )
        db_commit()
        flash('Cadastro realizado com sucesso! Faça login.', 'success')
        return redirect(url_for('index'))

    return render_template('cadastro.html', form={})


@app.route('/login_paciente', methods=['POST'])
def login_paciente():
    cpf   = request.form.get('cpf', '').strip().replace('.','').replace('-','')
    senha = request.form.get('senha', '')
    pac   = fetchone(db_execute("SELECT * FROM pacientes WHERE cpf = ?", (cpf,)))

    if pac and check_password_hash(pac['senha_hash'], senha):
        session.clear()
        session['paciente_id'] = pac['id']
        log_acesso(pac['id'], 'login')
        return redirect(url_for('painel_paciente', pid=pac['id']))

    flash('CPF ou senha incorretos.', 'danger')
    return redirect(url_for('index'))


@app.route('/logout')
def logout():
    pid    = session.pop('paciente_id', None)
    pro_id = session.pop('profissional_id', None)
    if pid:
        log_acesso(pid, 'logout')
    session.clear()
    flash('Sessão encerrada.', 'info')
    return redirect(url_for('index'))

# ── Password recovery ──────────────────────────────────────────────────────────

@app.route('/esqueci_senha', methods=['GET', 'POST'])
def esqueci_senha():
    if request.method == 'POST':
        cpf = request.form.get('cpf', '').strip().replace('.','').replace('-','')
        pac = fetchone(db_execute("SELECT * FROM pacientes WHERE cpf = ?", (cpf,)))

        if pac:
            token = gerar_token_recuperacao(cpf)
            link  = url_for('redefinir_senha', token=token, _external=True)

            if USE_MAIL and pac.get('email'):
                try:
                    msg = MailMessage(
                        subject='MeuDocMed — Recuperação de senha',
                        recipients=[pac['email']],
                        html=render_template('email_recuperacao.html',
                                             nome=pac['nome'], link=link)
                    )
                    mail.send(msg)
                    flash('Link de recuperação enviado para o seu e-mail. Válido por 30 minutos.', 'success')
                except Exception as e:
                    logger.error(f'Falha ao enviar e-mail de recuperação: {e}')
                    flash('Não foi possível enviar o e-mail. Tente novamente ou procure a unidade de saúde.', 'danger')
            elif not USE_MAIL:
                # Modo desenvolvimento: exibe o link diretamente (nunca em produção)
                if app.debug:
                    flash(f'[Dev] Link de recuperação (30 min): {link}', 'info')
            else:
                flash('Seu cadastro não possui e-mail registrado. '
                      'Procure a unidade de saúde com documento de identidade para redefinir a senha.', 'warning')
        else:
            # Não revela se o CPF existe (segurança)
            flash('Se este CPF estiver cadastrado e tiver e-mail registrado, '
                  'um link de recuperação será enviado.', 'info')

        return redirect(url_for('index'))

    return render_template('esqueci_senha.html')


@app.route('/redefinir_senha/<token>', methods=['GET', 'POST'])
def redefinir_senha(token):
    cpf = verificar_token_recuperacao(token)
    if not cpf:
        flash('Link de recuperação inválido ou expirado. Solicite um novo.', 'danger')
        return redirect(url_for('esqueci_senha'))

    pac = fetchone(db_execute("SELECT id, nome FROM pacientes WHERE cpf = ?", (cpf,)))
    if not pac:
        flash('Paciente não encontrado.', 'danger')
        return redirect(url_for('index'))

    if request.method == 'POST':
        nova_senha = request.form.get('nova_senha', '')
        confirmar  = request.form.get('confirmar', '')

        erros = []
        if not nova_senha:               erros.append('Nova senha é obrigatória.')
        if len(nova_senha) < 6:          erros.append('Senha deve ter ao menos 6 caracteres.')
        if nova_senha != confirmar:      erros.append('As senhas não coincidem.')

        if erros:
            for e in erros:
                flash(e, 'danger')
            return render_template('redefinir_senha.html', token=token, pac=pac)

        db_execute("UPDATE pacientes SET senha_hash = ? WHERE id = ?",
                   (generate_password_hash(nova_senha), pac['id']))
        db_commit()
        log_acesso(pac['id'], 'senha_redefinida', 'Senha redefinida via link de recuperação')
        flash('Senha redefinida com sucesso! Faça login.', 'success')
        return redirect(url_for('index'))

    return render_template('redefinir_senha.html', token=token, pac=pac)

# ── Professional registration & login ─────────────────────────────────────────

@app.route('/cadastro_profissional', methods=['GET', 'POST'])
def cadastro_profissional():
    if request.method == 'POST':
        nome              = request.form.get('nome', '').strip()
        tipo_profissional = request.form.get('tipo_profissional', '').strip()
        registro          = request.form.get('registro', '').strip().upper()
        cpf_prof          = request.form.get('cpf_prof', '').strip().replace('.','').replace('-','')
        especialidade     = request.form.get('especialidade', '').strip()
        email             = request.form.get('email', '').strip()
        senha             = request.form.get('senha', '')
        confirmar         = request.form.get('confirmar', '')

        exige_registro = tipo_profissional in TIPOS_COM_REGISTRO

        erros = []
        if not nome:
            erros.append('Nome é obrigatório.')
        if not tipo_profissional or tipo_profissional not in {t[0] for t in TIPOS_PROFISSIONAL}:
            erros.append('Selecione um tipo de profissional válido.')

        if exige_registro:
            if not registro:
                sigla = next((t[3] for t in TIPOS_PROFISSIONAL if t[0] == tipo_profissional), 'SIGLA')
                erros.append(f'Número de registro é obrigatório. Use o formato {sigla}/UF-NUMERO.')
            elif not validar_registro_profissional(registro):
                sigla = next((t[3] for t in TIPOS_PROFISSIONAL if t[0] == tipo_profissional), 'SIGLA')
                erros.append(f'Registro inválido. Use o formato {sigla}/UF-NUMERO com UF brasileira válida.')
            elif fetchone(db_execute("SELECT id FROM profissionais WHERE registro = ?", (registro,))):
                erros.append('Número de registro já cadastrado.')
        else:
            if not cpf_prof:
                erros.append('CPF é obrigatório para este tipo de profissional.')
            elif not validar_cpf(cpf_prof):
                erros.append('CPF inválido (dígitos verificadores incorretos).')
            elif fetchone(db_execute("SELECT id FROM profissionais WHERE cpf = ?", (cpf_prof,))):
                erros.append('CPF já cadastrado para outro profissional.')
            registro = f'CPF-{cpf_prof}'

        if not email:            erros.append('E-mail é obrigatório.')
        if not senha:            erros.append('Senha é obrigatória.')
        elif senha != confirmar: erros.append('As senhas não coincidem.')
        elif len(senha) < 6:     erros.append('Senha deve ter ao menos 6 caracteres.')

        if erros:
            for e in erros:
                flash(e, 'danger')
            return render_template('cadastro_profissional.html',
                                   form=request.form,
                                   tipos_profissional=TIPOS_PROFISSIONAL)

        senha_hash = generate_password_hash(senha)
        db_execute(
            """INSERT INTO profissionais
               (nome, tipo_profissional, registro, cpf, especialidade, email, senha_hash, criado_em)
               VALUES (?,?,?,?,?,?,?,?)""",
            (nome, tipo_profissional, registro,
             cpf_prof if not exige_registro else None,
             especialidade, email, senha_hash, now_str())
        )
        db_commit()
        flash('Cadastro profissional realizado! Faça login.', 'success')
        return redirect(url_for('index'))

    return render_template('cadastro_profissional.html',
                           form={},
                           tipos_profissional=TIPOS_PROFISSIONAL)


@app.route('/login_profissional', methods=['POST'])
def login_profissional():
    registro = request.form.get('registro', '').strip().upper()
    senha    = request.form.get('senha', '')
    prof     = fetchone(db_execute("SELECT * FROM profissionais WHERE registro = ?", (registro,)))

    if prof and check_password_hash(prof['senha_hash'], senha):
        session.clear()
        session['profissional_id']   = prof['id']
        session['profissional_nome'] = prof['nome']
        return redirect(url_for('portal_profissional'))

    flash('Registro ou senha incorretos.', 'danger')
    return redirect(url_for('index'))

# ── Access authorization routes ────────────────────────────────────────────────

@app.route('/profissional/solicitar/<int:pid>', methods=['GET', 'POST'])
@profissional_login_required
def solicitar_acesso(pid):
    pac = fetchone(db_execute("SELECT id, nome FROM pacientes WHERE id = ?", (pid,)))
    if not pac:
        abort(404)
    prof_id = session['profissional_id']

    if acesso_valido(pid, prof_id):
        return redirect(url_for('ver_paciente_prof', pid=pid))

    if request.method == 'POST':
        metodo  = request.form.get('metodo', 'aprovacao')
        duracao = int(request.form.get('duracao_minutos', ACESSO_DURACAO_MINUTOS))
        duracao = duracao if duracao in DURACOES_ACESSO else ACESSO_DURACAO_MINUTOS

        if metodo == 'senha':
            senha_pac = request.form.get('senha_paciente', '')
            pac_full  = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
            if pac_full and check_password_hash(pac_full['senha_hash'], senha_pac):
                db_execute(
                    "DELETE FROM acessos_autorizados WHERE paciente_id=? AND profissional_id=? AND status IN ('pendente', 'aprovado')",
                    (pid, prof_id)
                )
                db_execute(
                    """INSERT INTO acessos_autorizados
                       (paciente_id, profissional_id, status, metodo, duracao_minutos,
                        criado_em, expira_em, respondido_em)
                       VALUES (?,?,?,?,?,?,?,?)""",
                    (pid, prof_id, 'aprovado', 'senha', duracao,
                     now_iso(), acesso_expira_em(duracao), now_iso())
                )
                db_commit()
                prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (prof_id,)))
                log_acesso(pid, 'acesso_autorizado',
                           f'Acesso autorizado por senha ({duracao} min) — {prof["nome"]} ({prof["registro"]})',
                           ator='profissional', profissional_id=prof_id, profissional_nome=prof['nome'])
                flash(f'Acesso autorizado por {duracao} minutos.', 'success')
                return redirect(url_for('ver_paciente_prof', pid=pid))
            else:
                flash('Senha incorreta. O paciente deve digitar a própria senha.', 'danger')
        else:
            existente = fetchone(db_execute(
                "SELECT id, status FROM acessos_autorizados WHERE paciente_id=? AND profissional_id=? AND status IN ('pendente', 'aprovado')",
                (pid, prof_id)
            ))
            if existente:
                if existente['status'] == 'aprovado':
                    flash('Você já tem acesso ativo a este paciente.', 'info')
                else:
                    flash('Solicitação já enviada. Aguarde o paciente aprovar.', 'info')
            else:
                db_execute(
                    """INSERT INTO acessos_autorizados
                       (paciente_id, profissional_id, status, metodo, duracao_minutos, criado_em)
                       VALUES (?,?,?,?,?,?)""",
                    (pid, prof_id, 'pendente', 'aprovacao', duracao, now_iso())
                )
                db_commit()
                prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (prof_id,)))
                log_acesso(pid, 'solicitacao_acesso',
                           f'Solicitação de acesso enviada por {prof["nome"]} ({prof["registro"]})',
                           ator='profissional', profissional_id=prof_id, profissional_nome=prof['nome'])
                flash('Solicitação enviada! O paciente precisa aprovar no próprio dispositivo.', 'info')

    prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (prof_id,)))
    pendente = fetchone(db_execute(
        "SELECT id FROM acessos_autorizados WHERE paciente_id=? AND profissional_id=? AND status='pendente'",
        (pid, prof_id)
    ))
    return render_template('solicitar_acesso.html', pac=pac, prof=prof,
                           pendente=pendente, duracoes=DURACOES_ACESSO)


@app.route('/paciente/<int:pid>/autorizacoes')
@paciente_login_required
@owner_required
def autorizacoes(pid):
    pac = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    pendentes = fetchall(db_execute(
        """SELECT aa.*, p.nome as prof_nome, p.registro as prof_registro,
                  p.tipo_profissional as prof_tipo
           FROM acessos_autorizados aa
           JOIN profissionais p ON aa.profissional_id = p.id
           WHERE aa.paciente_id = ? AND aa.status = 'pendente'
           ORDER BY aa.criado_em DESC""", (pid,)
    ))
    historico = fetchall(db_execute(
        """SELECT aa.*, p.nome as prof_nome, p.registro as prof_registro
           FROM acessos_autorizados aa
           JOIN profissionais p ON aa.profissional_id = p.id
           WHERE aa.paciente_id = ? AND aa.status != 'pendente'
           ORDER BY aa.respondido_em DESC LIMIT 20""", (pid,)
    ))
    return render_template('autorizacoes.html', pac=pac, pendentes=pendentes, historico=historico)


@app.route('/paciente/<int:pid>/responder_acesso/<int:aa_id>', methods=['POST'])
@paciente_login_required
@owner_required
def responder_acesso(pid, aa_id):
    decisao = request.form.get('decisao')
    if decisao not in ('aprovado', 'recusado'):
        abort(400)

    aa = fetchone(db_execute(
        "SELECT * FROM acessos_autorizados WHERE id = ? AND paciente_id = ? AND status = 'pendente'",
        (aa_id, pid)
    ))
    if not aa:
        flash('Solicitação não encontrada ou já respondida.', 'warning')
        return redirect(url_for('autorizacoes', pid=pid))

    duracao         = aa.get('duracao_minutos', ACESSO_DURACAO_MINUTOS) or ACESSO_DURACAO_MINUTOS
    expira          = acesso_expira_em(duracao) if decisao == 'aprovado' else None
    permite_download = (decisao == 'aprovado' and request.form.get('permite_download') == '1')

    try:
        # Remove any existing active rows for this pair before approving,
        # so the partial unique index (pendente/aprovado) is not violated.
        if decisao == 'aprovado':
            db_execute(
                "DELETE FROM acessos_autorizados WHERE paciente_id=? AND profissional_id=? AND status IN ('aprovado', 'pendente') AND id != ?",
                (pid, aa['profissional_id'], aa_id)
            )

        db_execute(
            "UPDATE acessos_autorizados SET status=?, expira_em=?, respondido_em=?, permite_download=? WHERE id=?",
            (decisao, expira, now_iso(), permite_download, aa_id)
        )
        db_commit()
    except Exception as exc:
        logger.error(f'responder_acesso: DB error — {exc}')
        try:
            if USE_POSTGRES:
                g.db.rollback()
        except Exception:
            pass
        flash('Erro ao processar a solicitação. Tente novamente.', 'danger')
        return redirect(url_for('autorizacoes', pid=pid))

    prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (aa['profissional_id'],)))
    log_acesso(pid, f'acesso_{decisao}',
               f'Acesso {decisao} para {prof["nome"]} ({prof["registro"]}) — expira em {expira or "—"}')

    msg = f'Acesso aprovado por {duracao} minutos.' if decisao == 'aprovado' else 'Acesso recusado.'
    flash(msg, 'success' if decisao == 'aprovado' else 'info')
    return redirect(url_for('autorizacoes', pid=pid))

# ── Professional portal ────────────────────────────────────────────────────────

@app.route('/profissional')
@profissional_login_required
def portal_profissional():
    busca     = request.args.get('busca', '').strip()
    pacientes = []
    prof_id   = session['profissional_id']
    agora     = now_iso()
    if busca:
        pacientes = fetchall(db_execute(
            """SELECT id, nome, nascimento, cpf, sus, telefone
               FROM pacientes
               WHERE LOWER(nome) LIKE ? OR cpf LIKE ? OR sus LIKE ?
               ORDER BY nome""",
            (f'%{busca.lower()}%', f'%{busca}%', f'%{busca}%')
        ))
    prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (prof_id,)))
    status_acesso = {}
    for p in pacientes:
        aa = fetchone(db_execute(
            """SELECT status, expira_em FROM acessos_autorizados
               WHERE paciente_id = ? AND profissional_id = ?
               ORDER BY criado_em DESC LIMIT 1""",
            (p['id'], prof_id)
        ))
        if aa and aa['status'] == 'aprovado' and aa['expira_em'] and aa['expira_em'] > agora:
            status_acesso[p['id']] = 'ativo'
        elif aa and aa['status'] == 'pendente':
            status_acesso[p['id']] = 'pendente'
        else:
            status_acesso[p['id']] = 'sem_acesso'

    return render_template('portal_profissional.html',
                           prof=prof, pacientes=pacientes,
                           busca=busca, status_acesso=status_acesso)


@app.route('/profissional/paciente/<int:pid>')
@profissional_login_required
@acesso_autorizado_required
def ver_paciente_prof(pid):
    pac = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    if not pac:
        abort(404)

    categoria = request.args.get('categoria', '')
    busca     = request.args.get('busca', '').strip()
    ordem     = request.args.get('ordem', 'recente')
    order_sql = {'recente': 'data_upload DESC', 'antigo': 'data_upload ASC',
                 'nome': 'nome ASC'}.get(ordem, 'data_upload DESC')

    docs = _query_docs(pid, categoria, busca, order_sql)

    categorias_usadas = fetchall(db_execute(
        "SELECT DISTINCT categoria FROM documentos WHERE paciente_id = ? ORDER BY categoria", (pid,)
    ))
    stats = fetchall(db_execute(
        "SELECT categoria, COUNT(*) as total FROM documentos WHERE paciente_id = ? GROUP BY categoria ORDER BY total DESC",
        (pid,)
    ))
    meds_ativos = fetchall(db_execute(
        "SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 1 ORDER BY nome", (pid,)
    ))
    prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (session['profissional_id'],)))

    log_acesso(pid, 'acesso_prontuario',
               f'Prontuário visualizado por {prof["nome"]} ({prof["registro"]})',
               ator='profissional', profissional_id=prof['id'], profissional_nome=prof['nome'])

    return render_template('paciente_profissional.html',
                           pac=pac, docs=docs, prof=prof,
                           categorias=ALLOWED_CATEGORIES,
                           categorias_usadas=categorias_usadas,
                           categoria_ativa=categoria,
                           busca=busca, ordem=ordem,
                           stats=stats, meds_ativos=meds_ativos)


@app.route('/profissional/upload/<int:pid>', methods=['POST'])
@profissional_login_required
@acesso_autorizado_required
def upload_prof(pid):
    pac = fetchone(db_execute("SELECT id, nome FROM pacientes WHERE id = ?", (pid,)))
    if not pac:
        abort(404)

    if demo_docs_cheio(pid):
        flash(f'Limite da demonstração: {DEMO_MAX_DOCS} documentos neste prontuário.', 'warning')
        return redirect(url_for('ver_paciente_prof', pid=pid))
    prof      = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (session['profissional_id'],)))
    arquivo   = request.files.get('arquivo')
    nome_doc  = request.form.get('nome', '').strip()
    categoria = request.form.get('categoria', 'Outro')
    observ    = request.form.get('observacao', '').strip()

    if categoria not in ALLOWED_CATEGORIES:
        categoria = 'Outro'

    if not arquivo or arquivo.filename == '':
        flash('Nenhum arquivo selecionado.', 'danger')
        return redirect(url_for('ver_paciente_prof', pid=pid))

    if not allowed_file(arquivo.filename):
        flash('Tipo de arquivo não permitido.', 'danger')
        return redirect(url_for('ver_paciente_prof', pid=pid))

    if not nome_doc:
        nome_doc = secure_filename(arquivo.filename).rsplit('.', 1)[0]

    ext = arquivo.filename.rsplit('.', 1)[1].lower()

    # Salva primeiro localmente para validar MIME, depois envia para nuvem se necessário
    if USE_CLOUDINARY:
        nome_uuid, arquivo_url = save_uploaded_file(arquivo, ext)
        tamanho_kb = None
        mime       = arquivo.content_type or 'application/octet-stream'
    else:
        nome_uuid = f"{uuid.uuid4().hex}.{ext}"
        caminho   = os.path.join(app.config['UPLOAD_FOLDER'], nome_uuid)
        arquivo.save(caminho)
        if not validate_mime_type(caminho):
            os.remove(caminho)
            flash('Tipo de arquivo não permitido (verificação de conteúdo falhou).', 'danger')
            return redirect(url_for('ver_paciente_prof', pid=pid))
        tamanho_kb = round(os.path.getsize(caminho) / 1024)
        mime       = arquivo.content_type or 'application/octet-stream'
        arquivo_url = None

    db_execute(
        """INSERT INTO documentos
           (paciente_id, nome, categoria, arquivo, arquivo_url, mime_type, tamanho_kb,
            data_upload, observacao, enviado_por, profissional_id)
           VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
        (pid, nome_doc, categoria, nome_uuid, arquivo_url, mime, tamanho_kb,
         now_str(), observ, 'profissional', prof['id'])
    )
    db_commit()
    log_acesso(pid, 'upload',
               f'{nome_doc} ({categoria}) — enviado por {prof["nome"]} ({prof["registro"]})',
               ator='profissional', profissional_id=prof['id'], profissional_nome=prof['nome'])

    flash(f'Documento "{nome_doc}" adicionado ao prontuário do paciente.', 'success')
    return redirect(url_for('ver_paciente_prof', pid=pid))


@app.route('/profissional/doc/<int:pid>/<int:doc_id>')
@profissional_login_required
@acesso_autorizado_required
def ver_doc_prof(pid, doc_id):
    pac = fetchone(db_execute("SELECT id FROM pacientes WHERE id = ?", (pid,)))
    if not pac:
        abort(404)
    doc = fetchone(db_execute(
        "SELECT * FROM documentos WHERE id = ? AND paciente_id = ?", (doc_id, pid)
    ))
    if not doc:
        abort(404)
    prof = fetchone(db_execute("SELECT * FROM profissionais WHERE id = ?", (session['profissional_id'],)))

    # Verifica se o acesso autorizado permite download
    agora = now_iso()
    aa = fetchone(db_execute(
        "SELECT permite_download FROM acessos_autorizados "
        "WHERE paciente_id=? AND profissional_id=? AND status='aprovado' AND expira_em > ?",
        (pid, prof['id'], agora)
    ))
    permite_dl = bool(aa and aa.get('permite_download'))

    log_acesso(pid, 'visualizacao',
               f'{doc["nome"]} — {"download" if permite_dl else "visualização"} por {prof["nome"]} ({prof["registro"]})',
               ator='profissional', profissional_id=prof['id'], profissional_nome=prof['nome'])
    return serve_document(doc, inline=True, allow_download=permite_dl)

# ── Patient panel ──────────────────────────────────────────────────────────────

def _query_docs(pid, categoria, busca, order_sql):
    """Constrói a query de documentos com filtros opcionais de categoria, busca e ordenação."""
    # order_sql vem de um dicionário fixo — sem risco de SQL injection
    base = ("SELECT d.*, p.nome as prof_nome FROM documentos d "
            "LEFT JOIN profissionais p ON d.profissional_id = p.id "
            "WHERE d.paciente_id = ?")
    params = [pid]
    if categoria:
        base += " AND d.categoria = ?"
        params.append(categoria)
    if busca:
        base += " AND LOWER(d.nome) LIKE ?"
        params.append(f'%{busca.lower()}%')
    base += f" ORDER BY {order_sql}"
    return fetchall(db_execute(base, tuple(params)))


@app.route('/paciente/<int:pid>/pendentes_json')
@paciente_login_required
@owner_required
def pendentes_json(pid):
    """JSON endpoint polled by the patient dashboard notification bell."""
    from flask import jsonify
    rows = fetchall(db_execute(
        """SELECT aa.id, aa.duracao_minutos, aa.criado_em,
                  p.nome as prof_nome, p.tipo_profissional as prof_tipo, p.registro as prof_registro
           FROM acessos_autorizados aa
           JOIN profissionais p ON aa.profissional_id = p.id
           WHERE aa.paciente_id = ? AND aa.status = 'pendente'
           ORDER BY aa.criado_em DESC""",
        (pid,)
    ))
    pendentes = [dict(r) for r in rows]
    return jsonify({'pendentes': pendentes, 'count': len(pendentes)})


@app.route('/paciente/<int:pid>')
@paciente_login_required
@owner_required
def painel_paciente(pid):
    pac       = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    categoria = request.args.get('categoria', '')
    busca     = request.args.get('busca', '').strip()
    ordem     = request.args.get('ordem', 'recente')
    order_sql = {'recente': 'data_upload DESC', 'antigo': 'data_upload ASC',
                 'nome': 'nome ASC'}.get(ordem, 'data_upload DESC')

    docs = _query_docs(pid, categoria, busca, order_sql)

    categorias_usadas = fetchall(db_execute(
        "SELECT DISTINCT categoria FROM documentos WHERE paciente_id = ? ORDER BY categoria", (pid,)
    ))
    ultimos_acessos = fetchall(db_execute(
        "SELECT * FROM acessos WHERE paciente_id = ? ORDER BY momento DESC LIMIT 10", (pid,)
    ))
    stats = fetchall(db_execute(
        "SELECT categoria, COUNT(*) as total FROM documentos WHERE paciente_id = ? GROUP BY categoria ORDER BY total DESC",
        (pid,)
    ))
    pendentes_acesso = fetchall(db_execute(
        """SELECT aa.id, p.nome as prof_nome, p.registro as prof_registro
           FROM acessos_autorizados aa
           JOIN profissionais p ON aa.profissional_id = p.id
           WHERE aa.paciente_id = ? AND aa.status = 'pendente'
           ORDER BY aa.criado_em DESC""", (pid,)
    ))
    meds_ativos = fetchall(db_execute(
        "SELECT COUNT(*) as total FROM medicamentos WHERE paciente_id = ? AND ativo = 1", (pid,)
    ))
    total_meds = meds_ativos[0]['total'] if meds_ativos else 0

    return render_template('paciente.html',
                           pac=pac, docs=docs,
                           categorias=ALLOWED_CATEGORIES,
                           categorias_usadas=categorias_usadas,
                           categoria_ativa=categoria,
                           busca=busca, ordem=ordem,
                           ultimos_acessos=ultimos_acessos,
                           stats=stats,
                           pendentes_acesso=pendentes_acesso,
                           total_meds=total_meds)


@app.route('/upload/<int:pid>', methods=['POST'])
@paciente_login_required
@owner_required
def upload(pid):
    if demo_docs_cheio(pid):
        flash(f'Limite da demonstração: {DEMO_MAX_DOCS} documentos. Exclua algum ou aguarde a restauração automática.', 'warning')
        return redirect(url_for('painel_paciente', pid=pid))
    arquivo   = request.files.get('arquivo')
    nome_doc  = request.form.get('nome', '').strip()
    categoria = request.form.get('categoria', 'Outro')
    observ    = request.form.get('observacao', '').strip()

    if categoria not in ALLOWED_CATEGORIES:
        categoria = 'Outro'

    if not arquivo or arquivo.filename == '':
        flash('Nenhum arquivo selecionado.', 'danger')
        return redirect(url_for('painel_paciente', pid=pid))

    if not allowed_file(arquivo.filename):
        flash('Tipo de arquivo não permitido.', 'danger')
        return redirect(url_for('painel_paciente', pid=pid))

    if not nome_doc:
        nome_doc = secure_filename(arquivo.filename).rsplit('.', 1)[0]

    ext = arquivo.filename.rsplit('.', 1)[1].lower()

    if USE_CLOUDINARY:
        nome_uuid, arquivo_url = save_uploaded_file(arquivo, ext)
        tamanho_kb = None
        mime       = arquivo.content_type or 'application/octet-stream'
    else:
        nome_uuid = f"{uuid.uuid4().hex}.{ext}"
        caminho   = os.path.join(app.config['UPLOAD_FOLDER'], nome_uuid)
        arquivo.save(caminho)
        if not validate_mime_type(caminho):
            os.remove(caminho)
            flash('Tipo de arquivo não permitido (verificação de conteúdo falhou).', 'danger')
            return redirect(url_for('painel_paciente', pid=pid))
        tamanho_kb = round(os.path.getsize(caminho) / 1024)
        mime       = arquivo.content_type or 'application/octet-stream'
        arquivo_url = None

    db_execute(
        """INSERT INTO documentos
           (paciente_id, nome, categoria, arquivo, arquivo_url, mime_type, tamanho_kb,
            data_upload, observacao, enviado_por)
           VALUES (?,?,?,?,?,?,?,?,?,?)""",
        (pid, nome_doc, categoria, nome_uuid, arquivo_url, mime, tamanho_kb,
         now_str(), observ, 'paciente')
    )
    db_commit()
    log_acesso(pid, 'upload', f'{nome_doc} ({categoria})')
    flash(f'Documento "{nome_doc}" enviado com sucesso!', 'success')
    return redirect(url_for('painel_paciente', pid=pid))


@app.route('/doc/<int:pid>/<int:doc_id>')
@paciente_login_required
@owner_required
def ver_doc(pid, doc_id):
    doc = fetchone(db_execute(
        "SELECT * FROM documentos WHERE id = ? AND paciente_id = ?", (doc_id, pid)
    ))
    if not doc:
        abort(404)
    log_acesso(pid, 'visualizacao', doc['nome'])
    return serve_document(doc)


@app.route('/editar_doc/<int:pid>/<int:doc_id>', methods=['GET', 'POST'])
@paciente_login_required
@owner_required
def editar_doc(pid, doc_id):
    pac = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    doc = fetchone(db_execute(
        "SELECT * FROM documentos WHERE id = ? AND paciente_id = ?", (doc_id, pid)
    ))
    if not doc:
        abort(404)

    if request.method == 'POST':
        nome      = request.form.get('nome', '').strip()
        categoria = request.form.get('categoria', doc['categoria'])
        observ    = request.form.get('observacao', '').strip()

        if not nome:
            flash('Nome do documento é obrigatório.', 'danger')
            return render_template('editar_doc.html', pac=pac, doc=doc,
                                   categorias=ALLOWED_CATEGORIES)

        db_execute(
            "UPDATE documentos SET nome=?, categoria=?, observacao=? WHERE id=?",
            (nome, categoria, observ, doc_id)
        )
        db_commit()
        log_acesso(pid, 'edicao_documento', f'Documento "{nome}" editado')
        flash('Documento atualizado com sucesso.', 'success')
        return redirect(url_for('painel_paciente', pid=pid))

    return render_template('editar_doc.html', pac=pac, doc=doc,
                           categorias=ALLOWED_CATEGORIES)


@app.route('/delete_doc/<int:pid>/<int:doc_id>', methods=['POST'])
@paciente_login_required
@owner_required
def delete_doc(pid, doc_id):
    doc = fetchone(db_execute(
        "SELECT * FROM documentos WHERE id = ? AND paciente_id = ?", (doc_id, pid)
    ))
    if not doc:
        abort(404)

    delete_stored_file(doc['arquivo'], doc.get('arquivo_url'))

    db_execute("DELETE FROM documentos WHERE id = ?", (doc_id,))
    db_commit()
    log_acesso(pid, 'exclusao', doc['nome'])
    flash(f'Documento "{doc["nome"]}" removido.', 'success')
    return redirect(url_for('painel_paciente', pid=pid))


@app.route('/editar/<int:pid>', methods=['GET', 'POST'])
@paciente_login_required
@owner_required
def editar(pid):
    pac = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))

    if request.method == 'POST':
        nome       = request.form.get('nome', '').strip()
        nascimento = request.form.get('nascimento', '').strip()
        cpf        = request.form.get('cpf', '').strip().replace('.','').replace('-','')
        sus        = request.form.get('sus', '').strip()
        telefone   = request.form.get('telefone', '').strip()
        email      = request.form.get('email', '').strip()
        observ     = request.form.get('observacoes', '').strip()
        nova_senha = request.form.get('nova_senha', '')
        confirmar  = request.form.get('confirmar', '')

        erros = []
        if not nome: erros.append('Nome é obrigatório.')
        if nova_senha and nova_senha != confirmar:
            erros.append('As senhas não coincidem.')
        if nova_senha and len(nova_senha) < 6:
            erros.append('Nova senha deve ter ao menos 6 caracteres.')
        if cpf and not validar_cpf(cpf):
            erros.append('CPF inválido (dígitos verificadores incorretos).')
        if fetchone(db_execute("SELECT id FROM pacientes WHERE cpf = ? AND id != ?", (cpf, pid))):
            erros.append('CPF já cadastrado para outro paciente.')

        if erros:
            for e in erros:
                flash(e, 'danger')
            return render_template('editar.html', pac=pac)

        if nova_senha:
            db_execute(
                """UPDATE pacientes SET nome=?, nascimento=?, cpf=?, sus=?,
                   telefone=?, email=?, observacoes=?, senha_hash=? WHERE id=?""",
                (nome, nascimento, cpf, sus, telefone, email, observ,
                 generate_password_hash(nova_senha), pid)
            )
        else:
            db_execute(
                """UPDATE pacientes SET nome=?, nascimento=?, cpf=?, sus=?,
                   telefone=?, email=?, observacoes=? WHERE id=?""",
                (nome, nascimento, cpf, sus, telefone, email, observ, pid)
            )
        db_commit()
        log_acesso(pid, 'edicao_cadastro', 'Perfil atualizado pelo paciente')
        flash('Dados atualizados com sucesso!', 'success')
        return redirect(url_for('painel_paciente', pid=pid))

    return render_template('editar.html', pac=pac)


@app.route('/historico/<int:pid>')
@paciente_login_required
@owner_required
def historico(pid):
    pac     = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    acessos = fetchall(db_execute(
        "SELECT * FROM acessos WHERE paciente_id = ? ORDER BY momento DESC LIMIT 100", (pid,)
    ))
    return render_template('historico.html', pac=pac, acessos=acessos)


@app.route('/historico/<int:pid>/pdf')
@paciente_login_required
@owner_required
def historico_pdf(pid):
    try:
        from reportlab.lib.pagesizes import A4
        from reportlab.lib.units import cm
        from reportlab.platypus import (SimpleDocTemplate, Table, TableStyle,
                                        Paragraph, Spacer)
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib import colors
        from reportlab.lib.enums import TA_CENTER
    except ImportError:
        flash('Módulo reportlab não instalado. Execute: pip install reportlab', 'danger')
        return redirect(url_for('historico', pid=pid))

    pac     = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    acessos = fetchall(db_execute(
        "SELECT * FROM acessos WHERE paciente_id = ? ORDER BY momento DESC LIMIT 200", (pid,)
    ))

    buffer = BytesIO()
    doc = SimpleDocTemplate(buffer, pagesize=A4,
                            rightMargin=2*cm, leftMargin=2*cm,
                            topMargin=2*cm, bottomMargin=2*cm)
    styles = getSampleStyleSheet()
    titulo_style = ParagraphStyle('titulo', parent=styles['Title'],
                                  fontSize=16, spaceAfter=6, alignment=TA_CENTER)
    sub_style    = ParagraphStyle('sub', parent=styles['Normal'],
                                  fontSize=9, textColor=colors.grey,
                                  alignment=TA_CENTER, spaceAfter=12)
    cell_style   = ParagraphStyle('cell', parent=styles['Normal'], fontSize=7)

    cpf_fmt = f'{pac["cpf"][:3]}.{pac["cpf"][3:6]}.{pac["cpf"][6:9]}-{pac["cpf"][9:]}'

    story = [
        Paragraph('MeuDocMed — Histórico de Acessos', titulo_style),
        Paragraph(
            f'Paciente: {pac["nome"]} · CPF: {cpf_fmt} · Gerado em: {now_str()}',
            sub_style
        ),
    ]

    tipo_labels = {
        'login': 'Login', 'logout': 'Logout', 'upload': 'Upload',
        'exclusao': 'Exclusão', 'visualizacao': 'Visualização',
        'edicao_cadastro': 'Edição Perfil', 'edicao_documento': 'Edição Doc.',
        'acesso_prontuario': 'Acesso Prontuário',
        'acesso_autorizado': 'Acesso Autorizado', 'acesso_recusado': 'Acesso Recusado',
        'solicitacao_acesso': 'Solicitação', 'senha_redefinida': 'Senha Redefinida',
    }

    headers = ['Data/Hora', 'Tipo', 'Descrição', 'IP', 'Ator']
    data    = [headers]
    for a in acessos:
        data.append([
            a['momento'],
            tipo_labels.get(a['tipo'], a['tipo']),
            Paragraph(a['descricao'] or '—', cell_style),
            a['ip'] or '—',
            a['ator'],
        ])

    table = Table(data, colWidths=[3.5*cm, 3*cm, 6*cm, 2.5*cm, 2*cm])
    table.setStyle(TableStyle([
        ('BACKGROUND',     (0, 0), (-1, 0), colors.HexColor('#2d5a3d')),
        ('TEXTCOLOR',      (0, 0), (-1, 0), colors.white),
        ('FONTNAME',       (0, 0), (-1, 0), 'Helvetica-Bold'),
        ('FONTSIZE',       (0, 0), (-1, 0), 9),
        ('FONTSIZE',       (0, 1), (-1, -1), 7),
        ('ALIGN',          (0, 0), (-1, -1), 'LEFT'),
        ('VALIGN',         (0, 0), (-1, -1), 'TOP'),
        ('ROWBACKGROUNDS', (0, 1), (-1, -1), [colors.white, colors.HexColor('#f5f5f5')]),
        ('GRID',           (0, 0), (-1, -1), 0.25, colors.lightgrey),
        ('TOPPADDING',     (0, 0), (-1, -1), 3),
        ('BOTTOMPADDING',  (0, 0), (-1, -1), 3),
        ('LEFTPADDING',    (0, 0), (-1, -1), 4),
    ]))
    story.append(table)
    doc.build(story)

    buffer.seek(0)
    response = make_response(buffer.read())
    response.headers['Content-Type']        = 'application/pdf'
    response.headers['Content-Disposition'] = (
        f'attachment; filename=historico_{pac["cpf"]}_{datetime.now().strftime("%Y%m%d")}.pdf'
    )
    return response


@app.route('/deletar_conta/<int:pid>', methods=['POST'])
@paciente_login_required
@owner_required
def deletar_conta(pid):
    docs = fetchall(db_execute(
        "SELECT arquivo, arquivo_url FROM documentos WHERE paciente_id = ?", (pid,)
    ))
    for doc in docs:
        delete_stored_file(doc['arquivo'], doc.get('arquivo_url'))

    db_execute("DELETE FROM pacientes WHERE id = ?", (pid,))
    db_commit()
    session.clear()
    flash('Conta removida permanentemente.', 'info')
    return redirect(url_for('index'))

# ── Medications CRUD ───────────────────────────────────────────────────────────

@app.route('/paciente/<int:pid>/medicamentos')
@paciente_login_required
@owner_required
def medicamentos(pid):
    pac      = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    ativos   = fetchall(db_execute(
        "SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 1 ORDER BY nome", (pid,)
    ))
    inativos = fetchall(db_execute(
        "SELECT * FROM medicamentos WHERE paciente_id = ? AND ativo = 0 ORDER BY nome", (pid,)
    ))
    return render_template('medicamentos.html', pac=pac, ativos=ativos,
                           inativos=inativos, vias=VIAS_ADMINISTRACAO)


@app.route('/paciente/<int:pid>/medicamentos/novo', methods=['POST'])
@paciente_login_required
@owner_required
def novo_medicamento(pid):
    nome          = request.form.get('nome', '').strip()
    dose          = request.form.get('dose', '').strip()
    frequencia    = request.form.get('frequencia', '').strip()
    via           = request.form.get('via', '').strip()
    inicio        = request.form.get('inicio', '').strip()
    fim           = request.form.get('fim', '').strip()
    prescrito_por = request.form.get('prescrito_por', '').strip()
    observacoes   = request.form.get('observacoes', '').strip()

    if not nome:
        flash('Nome do medicamento é obrigatório.', 'danger')
        return redirect(url_for('medicamentos', pid=pid))

    db_execute(
        """INSERT INTO medicamentos
           (paciente_id, nome, dose, frequencia, via, inicio, fim,
            prescrito_por, observacoes, ativo, criado_em)
           VALUES (?,?,?,?,?,?,?,?,?,1,?)""",
        (pid, nome, dose, frequencia, via,
         inicio or None, fim or None,
         prescrito_por, observacoes, now_str())
    )
    db_commit()
    flash(f'Medicamento "{nome}" adicionado.', 'success')
    return redirect(url_for('medicamentos', pid=pid))


@app.route('/paciente/<int:pid>/medicamentos/<int:med_id>/editar', methods=['GET', 'POST'])
@paciente_login_required
@owner_required
def editar_medicamento(pid, med_id):
    pac = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    med = fetchone(db_execute(
        "SELECT * FROM medicamentos WHERE id = ? AND paciente_id = ?", (med_id, pid)
    ))
    if not med:
        abort(404)

    if request.method == 'POST':
        nome          = request.form.get('nome', '').strip()
        dose          = request.form.get('dose', '').strip()
        frequencia    = request.form.get('frequencia', '').strip()
        via           = request.form.get('via', '').strip()
        inicio        = request.form.get('inicio', '').strip()
        fim           = request.form.get('fim', '').strip()
        prescrito_por = request.form.get('prescrito_por', '').strip()
        observacoes   = request.form.get('observacoes', '').strip()
        ativo         = 1 if request.form.get('ativo') else 0

        if not nome:
            flash('Nome é obrigatório.', 'danger')
            return render_template('editar_medicamento.html', pac=pac, med=med,
                                   vias=VIAS_ADMINISTRACAO)

        db_execute(
            """UPDATE medicamentos SET nome=?, dose=?, frequencia=?, via=?,
               inicio=?, fim=?, prescrito_por=?, observacoes=?, ativo=? WHERE id=?""",
            (nome, dose, frequencia, via,
             inicio or None, fim or None,
             prescrito_por, observacoes, ativo, med_id)
        )
        db_commit()
        flash('Medicamento atualizado.', 'success')
        return redirect(url_for('medicamentos', pid=pid))

    return render_template('editar_medicamento.html', pac=pac, med=med,
                           vias=VIAS_ADMINISTRACAO)


@app.route('/paciente/<int:pid>/medicamentos/<int:med_id>/deletar', methods=['POST'])
@paciente_login_required
@owner_required
def deletar_medicamento(pid, med_id):
    med = fetchone(db_execute(
        "SELECT nome FROM medicamentos WHERE id = ? AND paciente_id = ?", (med_id, pid)
    ))
    if not med:
        abort(404)
    db_execute("DELETE FROM medicamentos WHERE id = ?", (med_id,))
    db_commit()
    flash(f'Medicamento "{med["nome"]}" removido.', 'success')
    return redirect(url_for('medicamentos', pid=pid))

# ── Document sharing (links temporários) ──────────────────────────────────────

@app.route('/paciente/<int:pid>/compartilhar', methods=['GET', 'POST'])
@paciente_login_required
@owner_required
def gerenciar_compartilhamentos(pid):
    pac   = fetchone(db_execute("SELECT * FROM pacientes WHERE id = ?", (pid,)))
    links = fetchall(db_execute(
        "SELECT * FROM links_compartilhamento WHERE paciente_id = ? ORDER BY criado_em DESC",
        (pid,)
    ))
    agora = now_iso()

    if request.method == 'POST':
        descricao    = request.form.get('descricao', '').strip()
        horas        = int(request.form.get('duracao_horas', 24))
        horas        = min(max(horas, 1), 168)  # 1h a 7 dias
        expira       = (datetime.now() + timedelta(hours=horas)).strftime('%Y-%m-%d %H:%M:%S')
        token        = gerar_token_compartilhamento()

        db_execute(
            """INSERT INTO links_compartilhamento
               (paciente_id, token, descricao, expira_em, criado_em, ativo)
               VALUES (?,?,?,?,?,1)""",
            (pid, token, descricao, expira, now_iso())
        )
        db_commit()
        link_url = url_for('ver_compartilhamento', token=token, _external=True)
        flash(f'Link criado e válido por {horas}h. Copie e envie ao profissional: {link_url}', 'success')
        return redirect(url_for('gerenciar_compartilhamentos', pid=pid))

    return render_template('compartilhamentos.html', pac=pac, links=links, agora=agora)


@app.route('/paciente/<int:pid>/compartilhar/<int:link_id>/revogar', methods=['POST'])
@paciente_login_required
@owner_required
def revogar_compartilhamento(pid, link_id):
    db_execute(
        "UPDATE links_compartilhamento SET ativo = 0 WHERE id = ? AND paciente_id = ?",
        (link_id, pid)
    )
    db_commit()
    flash('Link revogado com sucesso.', 'info')
    return redirect(url_for('gerenciar_compartilhamentos', pid=pid))


@app.route('/compartilhamento/<token>')
def ver_compartilhamento(token):
    """Rota pública (sem login) para acesso via link temporário."""
    agora = now_iso()
    link  = fetchone(db_execute(
        """SELECT lc.*, p.nome as pac_nome
           FROM links_compartilhamento lc
           JOIN pacientes p ON lc.paciente_id = p.id
           WHERE lc.token = ? AND lc.ativo = 1 AND lc.expira_em > ?""",
        (token, agora)
    ))
    if not link:
        return render_template('erro.html', codigo=404,
                               msg='Link inválido, expirado ou revogado.'), 404

    db_execute(
        "UPDATE links_compartilhamento SET acessado_em = ? WHERE token = ?",
        (agora, token)
    )
    db_commit()

    docs = fetchall(db_execute(
        """SELECT d.*, p.nome as prof_nome FROM documentos d
           LEFT JOIN profissionais p ON d.profissional_id = p.id
           WHERE d.paciente_id = ?
           ORDER BY d.data_upload DESC""",
        (link['paciente_id'],)
    ))
    return render_template('ver_compartilhamento.html', link=link, docs=docs, token=token)


@app.route('/compartilhamento/<token>/doc/<int:doc_id>')
def ver_doc_compartilhado(token, doc_id):
    agora = now_iso()
    link  = fetchone(db_execute(
        "SELECT * FROM links_compartilhamento WHERE token = ? AND ativo = 1 AND expira_em > ?",
        (token, agora)
    ))
    if not link:
        abort(404)
    doc = fetchone(db_execute(
        "SELECT * FROM documentos WHERE id = ? AND paciente_id = ?",
        (doc_id, link['paciente_id'])
    ))
    if not doc:
        abort(404)
    return serve_document(doc)

# ── PWA routes ────────────────────────────────────────────────────────────────

@app.route('/sw.js')
def service_worker():
    return send_from_directory(
        os.path.join(BASE_DIR, 'static'), 'sw.js',
        mimetype='application/javascript'
    )

@app.route('/offline')
def offline():
    return render_template('offline.html'), 200


@app.route('/manifest.json')
def manifest():
    from flask import jsonify
    data = {
        "name": "MeuDocMed",
        "short_name": "MeuDocMed",
        "description": "Gestão de documentos médicos para atenção primária",
        "start_url": "/",
        "display": "standalone",
        "background_color": "#ffffff",
        "theme_color": "#2d5a3d",
        "icons": [
            {"src": "/static/icons/icon-192.png", "sizes": "192x192", "type": "image/png"},
            {"src": "/static/icons/icon-512.png", "sizes": "512x512", "type": "image/png"}
        ]
    }
    from flask import Response
    import json
    return Response(json.dumps(data), mimetype='application/manifest+json')

# ── Error handlers ─────────────────────────────────────────────────────────────

@app.errorhandler(403)
def forbidden(e):
    return render_template('erro.html', codigo=403, msg='Acesso não autorizado.'), 403

@app.errorhandler(404)
def not_found(e):
    return render_template('erro.html', codigo=404, msg='Página ou documento não encontrado.'), 404

@app.errorhandler(413)
def too_large(e):
    flash(f'Arquivo muito grande. Limite: {MAX_FILE_MB} MB.', 'danger')
    return redirect(request.referrer or url_for('index'))

# ── Entry point ────────────────────────────────────────────────────────────────

_db_initialized = False

@app.before_request
def ensure_db():
    global _db_initialized
    if request.endpoint == 'healthz':
        return
    if not _db_initialized:
        init_db()
        _db_initialized = True

@app.route('/healthz')
def healthz():
    """Rota leve para monitores de uptime (não acessa o banco)."""
    return 'ok', 200

# ── Modo demonstração: código ──────────────────────────────────────────────────

import time as _time

_demo_last_reset    = 0.0
_demo_last_activity = 0.0
_DEMO_ISENTOS       = {None, 'static', 'healthz', 'service_worker', 'manifest'}
_DEMO_BLOQUEADOS    = {'cadastro', 'cadastro_profissional', 'esqueci_senha',
                       'redefinir_senha', 'deletar_conta', 'editar'}

def demo_docs_cheio(pid):
    if not DEMO_MODE:
        return False
    row = fetchone(db_execute(
        "SELECT COUNT(*) AS n FROM documentos WHERE paciente_id = ?", (pid,)))
    return bool(row and row['n'] >= DEMO_MAX_DOCS)

def _demo_pdf(caminho, titulo, linhas):
    """Gera um PDF simples e fictício para o prontuário de exemplo."""
    from reportlab.lib.pagesizes import A4
    from reportlab.pdfgen import canvas
    c = canvas.Canvas(caminho, pagesize=A4)
    _, h = A4
    c.setFont('Helvetica-Bold', 16)
    c.drawString(50, h - 70, titulo)
    c.setFont('Helvetica-Oblique', 10)
    c.setFillGray(0.4)
    c.drawString(50, h - 90, 'DOCUMENTO FICTÍCIO — gerado apenas para demonstração do MeuDocMed.')
    c.setFillGray(0)
    c.setFont('Helvetica', 12)
    y = h - 130
    for linha in linhas:
        c.drawString(50, y, linha)
        y -= 20
    c.showPage()
    c.save()

_DEMO_DOCS = [
    ('Hemograma completo (exemplo)', 'Exame Laboratorial', 'paciente',
     'Resultado fictício de hemograma.',
     ['Hemoglobina: 13,8 g/dL', 'Leucócitos: 7.200 /mm³', 'Plaquetas: 245.000 /mm³',
      'Todos os valores dentro da normalidade (dados inventados).']),
    ('Radiografia de tórax — laudo (exemplo)', 'Exame de Imagem', 'paciente',
     'Laudo fictício.',
     ['Campos pulmonares limpos.', 'Área cardíaca dentro dos limites normais.',
      'Sem alterações pleuro-parenquimatosas.']),
    ('Receita — Losartana (exemplo)', 'Receita', 'paciente',
     'Receita fictícia.',
     ['Losartana potássica 50 mg', 'Tomar 1 comprimido por via oral, 1 vez ao dia.',
      'Uso contínuo. (Receita inventada para a demonstração.)']),
    ('Cartão de vacinação (exemplo)', 'Vacina', 'paciente',
     'Registro fictício.',
     ['Influenza — dose anual', 'Hepatite B — esquema completo',
      'dT (difteria e tétano) — reforço']),
    ('Eletrocardiograma — laudo (exemplo)', 'Laudo', 'profissional',
     'Documento enviado pelo profissional (fictício).',
     ['Ritmo sinusal, FC 72 bpm.', 'Sem sinais de isquemia.',
      'Laudo inventado — exemplo de documento enviado pelo profissional.']),
]

def demo_reset():
    """Restaura o ambiente: remove tudo que não é demo e recria os dados de exemplo.
    Os IDs das contas demo são preservados (sessões abertas continuam válidas)."""
    try:
        # 1) Arquivos físicos
        for nome in os.listdir(UPLOAD_FOLDER):
            p = os.path.join(UPLOAD_FOLDER, nome)
            if os.path.isfile(p):
                try:
                    os.remove(p)
                except OSError:
                    pass

        # 2) Qualquer conta que não seja a demo (cascata limpa o resto)
        db_execute("DELETE FROM pacientes WHERE cpf != ?", (DEMO_CPF,))
        db_execute("DELETE FROM profissionais WHERE registro != ?", (DEMO_REGISTRO,))
        db_commit()

        # 3) Contas demo (cria ou restaura)
        senha_hash = generate_password_hash(DEMO_SENHA)
        pac = fetchone(db_execute("SELECT id FROM pacientes WHERE cpf = ?", (DEMO_CPF,)))
        dados_pac = ('Maria Demonstração', '1985-04-12', DEMO_CPF, '700000000000000',
                     '(21) 90000-0000', 'demo@example.com',
                     'Paciente fictícia para demonstração. Hipertensão leve (dados inventados).',
                     senha_hash)
        if pac is None:
            db_execute(
                """INSERT INTO pacientes
                   (nome, nascimento, cpf, sus, telefone, email, observacoes, senha_hash, criado_em)
                   VALUES (?,?,?,?,?,?,?,?,?)""", dados_pac + (now_str(),))
        else:
            db_execute(
                """UPDATE pacientes SET nome=?, nascimento=?, cpf=?, sus=?, telefone=?,
                   email=?, observacoes=?, senha_hash=? WHERE id=?""", dados_pac + (pac['id'],))
        db_commit()

        prof = fetchone(db_execute("SELECT id FROM profissionais WHERE registro = ?", (DEMO_REGISTRO,)))
        dados_prof = ('Dr. Demo Silva', 'medico', 'Clínica Médica', 'demo.prof@example.com', senha_hash)
        if prof is None:
            db_execute(
                """INSERT INTO profissionais
                   (nome, tipo_profissional, registro, especialidade, email, senha_hash, criado_em)
                   VALUES (?,?,?,?,?,?,?)""",
                (dados_prof[0], dados_prof[1], DEMO_REGISTRO, dados_prof[2],
                 dados_prof[3], dados_prof[4], now_str()))
        else:
            db_execute(
                """UPDATE profissionais SET nome=?, tipo_profissional=?, especialidade=?,
                   email=?, senha_hash=? WHERE id=?""", dados_prof + (prof['id'],))
        db_commit()

        pac  = fetchone(db_execute("SELECT id FROM pacientes WHERE cpf = ?", (DEMO_CPF,)))
        prof = fetchone(db_execute("SELECT id FROM profissionais WHERE registro = ?", (DEMO_REGISTRO,)))
        pid, prof_id = pac['id'], prof['id']

        # 4) Limpa dados da conta demo
        for tabela in ('documentos', 'acessos', 'acessos_autorizados',
                       'medicamentos', 'links_compartilhamento'):
            db_execute(f"DELETE FROM {tabela} WHERE paciente_id = ?", (pid,))
        db_commit()

        # 5) Recria documentos de exemplo
        for nome, categoria, origem, obs, linhas in _DEMO_DOCS:
            arquivo = f"{uuid.uuid4().hex}.pdf"
            caminho = os.path.join(UPLOAD_FOLDER, arquivo)
            _demo_pdf(caminho, nome, linhas)
            kb = max(1, round(os.path.getsize(caminho) / 1024))
            db_execute(
                """INSERT INTO documentos
                   (paciente_id, nome, categoria, arquivo, arquivo_url, mime_type, tamanho_kb,
                    data_upload, observacao, enviado_por, profissional_id)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (pid, nome, categoria, arquivo, None, 'application/pdf', kb,
                 now_str(), obs, origem, prof_id if origem == 'profissional' else None))

        # 6) Medicamentos de exemplo
        db_execute(
            """INSERT INTO medicamentos
               (paciente_id, nome, dose, frequencia, via, inicio, fim, prescrito_por, observacoes, ativo, criado_em)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, 'Losartana', '50 mg', '1 vez ao dia', 'Oral', '2024-03-01', '',
             'Dr. Demo Silva', 'Uso contínuo (exemplo fictício).', 1, now_str()))
        db_execute(
            """INSERT INTO medicamentos
               (paciente_id, nome, dose, frequencia, via, inicio, fim, prescrito_por, observacoes, ativo, criado_em)
               VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
            (pid, 'Amoxicilina', '500 mg', '8 em 8 horas', 'Oral', '2025-01-10', '2025-01-17',
             'Dr. Demo Silva', 'Tratamento concluído (exemplo fictício).', 0, now_str()))
        db_commit()
        logger.info('Modo demo: ambiente restaurado.')
        return True
    except Exception as e:
        logger.error(f'Falha ao restaurar o ambiente demo: {e}')
        try:
            get_db().rollback()
        except Exception:
            pass
        return False

def demo_maintenance():
    """Restaura na primeira requisição do processo e, depois, a cada DEMO_RESET_HOURS
    (somente se ninguém usou o site nos últimos 10 min, para não atrapalhar visitantes)."""
    global _demo_last_reset, _demo_last_activity
    agora   = _time.time()
    ocioso  = agora - _demo_last_activity
    vencido = agora - _demo_last_reset > DEMO_RESET_HOURS * 3600
    if _demo_last_reset == 0 or (vencido and ocioso > 600):
        if demo_reset():
            _demo_last_reset = agora
    _demo_last_activity = agora

@app.before_request
def demo_before():
    if not DEMO_MODE or request.endpoint in _DEMO_ISENTOS:
        return
    demo_maintenance()
    if request.method == 'POST' and request.endpoint in _DEMO_BLOQUEADOS:
        flash('Função desativada no modo demonstração (nenhum dado real é coletado). '
              'Use as contas de exemplo.', 'info')
        return redirect(request.referrer or url_for('index'))

@app.route('/demo/paciente')
def demo_paciente():
    if not DEMO_MODE:
        abort(404)
    pac = fetchone(db_execute("SELECT id FROM pacientes WHERE cpf = ?", (DEMO_CPF,)))
    if not pac:
        abort(404)
    session.clear()
    session['paciente_id'] = pac['id']
    log_acesso(pac['id'], 'login', 'Entrada pelo modo demonstração')
    return redirect(url_for('painel_paciente', pid=pac['id']))

@app.route('/demo/profissional')
def demo_profissional():
    if not DEMO_MODE:
        abort(404)
    prof = fetchone(db_execute("SELECT id, nome FROM profissionais WHERE registro = ?", (DEMO_REGISTRO,)))
    if not prof:
        abort(404)
    session.clear()
    session['profissional_id']   = prof['id']
    session['profissional_nome'] = prof['nome']
    return redirect(url_for('portal_profissional'))

_DEMO_BANNER = """
<style>body{padding-bottom:110px !important}</style>
<div id="demo-banner" style="position:fixed;left:0;right:0;bottom:0;z-index:99999;background:#1f3d2b;color:#fff;font:14px/1.45 system-ui,-apple-system,Segoe UI,sans-serif;padding:10px 40px 10px 14px;display:flex;flex-wrap:wrap;gap:6px 16px;align-items:center;justify-content:center;box-shadow:0 -2px 10px rgba(0,0,0,.3)">
  <span><strong>Ambiente de demonstração</strong> · dados fictícios. Não envie informações reais: tudo é apagado periodicamente.</span>
  <span>
    <a href="/demo/paciente" style="color:#1f3d2b;background:#e8f3ec;padding:4px 10px;border-radius:6px;text-decoration:none;font-weight:600;margin-right:6px">Entrar como paciente</a>
    <a href="/demo/profissional" style="color:#1f3d2b;background:#e8f3ec;padding:4px 10px;border-radius:6px;text-decoration:none;font-weight:600">Entrar como profissional</a>
  </span>
  <span style="opacity:.85;font-size:13px">Senha de autorização do paciente: <code style="background:rgba(255,255,255,.15);padding:1px 6px;border-radius:4px">demo1234</code> · Dica: abra o outro perfil em uma janela anônima.</span>
  <button onclick="document.getElementById('demo-banner').remove()" aria-label="Fechar aviso" style="position:absolute;top:6px;right:10px;background:none;border:0;color:#fff;font-size:20px;cursor:pointer;line-height:1">×</button>
</div>
"""

@app.after_request
def demo_banner(resp):
    if (not DEMO_MODE or resp.direct_passthrough or resp.mimetype != 'text/html'
            or 300 <= resp.status_code < 400):
        return resp
    html = resp.get_data(as_text=True)
    idx = html.rfind('</body>')
    if idx != -1:
        resp.set_data(html[:idx] + _DEMO_BANNER + html[idx:])
    return resp

if __name__ == '__main__':
    port = int(os.environ.get('PORT', 5000))
    app.run(host='0.0.0.0', port=port, debug=not (os.environ.get('RENDER') or DEMO_MODE))
