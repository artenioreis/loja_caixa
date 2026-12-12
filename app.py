from flask import Flask, render_template, request, redirect, url_for, flash, jsonify, session, make_response
from flask_login import LoginManager, login_user, logout_user, login_required, current_user
from database import db
from sqlalchemy import func, inspect, or_, text, update
from models import (Usuario, Produto, Venda, ItemVenda, MovimentoCaixa,
                    Configuracao, MovimentoEstoque, PagamentoPix)
# Importações de data/hora atualizadas (agora usando APENAS HORA LOCAL)
from datetime import datetime, timedelta, date, time
import hashlib
import hmac
import io
import json
import logging
import os
import secrets
import threading
import time as _time
from logging.handlers import RotatingFileHandler
from urllib.parse import urlsplit

# Cliente HTTP usado na integração PIX (Mercado Pago).
# Importação opcional para o sistema continuar funcionando sem a dependência.
try:
    import requests
except ImportError:  # pragma: no cover - só ocorre se requirements não foi instalado
    requests = None
# NOVAS IMPORTAÇÕES PARA UPLOAD E NOME DE ARQUIVO SEGURO
from werkzeug.utils import secure_filename

# =======================================================
#               INÍCIO DAS NOVAS IMPORTAÇÕES (EXCEL)
# =======================================================
import pandas as pd
# =======================================================
#                FIM DAS NOVAS IMPORTAÇÕES
# =======================================================


# --- CONFIGURAÇÕES DE UPLOAD ---
# Caminho relativo (a partir da raiz do app) para servir os arquivos
UPLOAD_FOLDER_REL = 'static/uploads/produtos'
ALLOWED_EXTENSIONS = {'png', 'jpg', 'jpeg', 'gif'}

def allowed_file(filename):
    """Verifica se a extensão do arquivo é permitida"""
    return '.' in filename and \
           filename.rsplit('.', 1)[1].lower() in ALLOWED_EXTENSIONS
# -------------------------------

# =========================================================
#           VALIDAÇÃO E CONVERSÃO DE DADOS
# =========================================================

class DadosInvalidos(Exception):
    """Erro de validação de dados enviados pelo usuário."""
    pass


class FalhaPix(Exception):
    """Falha de comunicação/negócio com o provedor de PIX (Mercado Pago)."""
    pass


def _texto(valor, campo, obrigatorio=False, max_len=None):
    """Normaliza um texto vindo de formulário/JSON."""
    if valor is None:
        valor = ''
    valor = str(valor).strip()
    if obrigatorio and not valor:
        raise DadosInvalidos(f'O campo "{campo}" é obrigatório.')
    if max_len and len(valor) > max_len:
        valor = valor[:max_len]
    return valor


def _decimal(valor, campo, padrao=None):
    """Converte texto em float aceitando vírgula como separador decimal."""
    if valor is None or str(valor).strip() == '':
        if padrao is not None:
            return float(padrao)
        raise DadosInvalidos(f'Informe um valor para "{campo}".')
    texto = str(valor).strip()
    if ',' in texto:
        texto = texto.replace('.', '').replace(',', '.')
    try:
        return float(texto)
    except (TypeError, ValueError):
        raise DadosInvalidos(f'Valor numérico inválido em "{campo}".')


def _inteiro(valor, campo, padrao=None):
    """Converte texto em int de forma segura."""
    if valor is None or str(valor).strip() == '':
        if padrao is not None:
            return int(padrao)
        raise DadosInvalidos(f'Informe um valor para "{campo}".')
    try:
        return int(float(str(valor).strip().replace(',', '.')))
    except (TypeError, ValueError):
        raise DadosInvalidos(f'Valor inteiro inválido em "{campo}".')


def _email_valido(valor):
    """Validação simples de e-mail (formato usuario@dominio.tld)."""
    email = _texto(valor, 'Email', obrigatorio=True, max_len=100).lower()
    if ' ' in email or email.count('@') != 1:
        raise DadosInvalidos('Informe um email válido.')
    usuario, dominio = email.split('@', 1)
    if not usuario or '.' not in dominio or dominio.startswith('.') or dominio.endswith('.'):
        raise DadosInvalidos('Informe um email válido.')
    return email


def _money(valor):
    """Arredonda valores monetários para 2 casas decimais."""
    return round(float(valor or 0) + 1e-9, 2)


def _gerar_numero_venda(prefixo='V'):
    """Gera um número único para venda/orçamento (cabe em String(20))."""
    base = f"{prefixo}{int(datetime.now().timestamp())}"
    sufixo = secrets.token_hex(2).upper()
    return f"{base}{sufixo}"[:20]


def _url_interna_segura(target):
    """Garante que o redirecionamento pós-login fique no próprio sistema."""
    if not target:
        return False
    if '\\' in target or target.startswith('//'):
        return False
    partes = urlsplit(target)
    if partes.scheme or partes.netloc:
        return False
    return target.startswith('/')


def _referrer_interno():
    """Devolve o caminho do referrer apenas se for do mesmo servidor."""
    referrer = request.referrer
    if not referrer:
        return None
    partes = urlsplit(referrer)
    if partes.netloc and partes.netloc != request.host:
        return None
    caminho = partes.path or ''
    if not caminho.startswith('/'):
        return None
    if partes.query:
        caminho = f'{caminho}?{partes.query}'
    return caminho


def _normalizar_codigo_barras(valor):
    """Converte códigos de barras lidos do Excel em texto sem perder zeros."""
    if valor is None:
        return ''
    try:
        if pd.isna(valor):
            return ''
    except (TypeError, ValueError):
        pass

    texto = str(valor).strip()
    if texto.lower() in ('', 'nan', 'none'):
        return ''

    # floats lidos pelo pandas viram "7890001.0" — remove a parte decimal
    if texto.endswith('.0'):
        try:
            return str(int(float(texto)))
        except ValueError:
            pass
    return texto


def _carregar_secret_key(app):
    """Carrega a SECRET_KEY do ambiente ou de um arquivo local persistente."""
    chave = os.environ.get('CAIXA_NSG_SECRET_KEY')
    if chave:
        return chave

    caminho = os.path.join(app.instance_path, '.secret_key')
    try:
        os.makedirs(app.instance_path, exist_ok=True)
        if os.path.exists(caminho):
            with open(caminho, 'r', encoding='utf-8') as arquivo:
                chave = arquivo.read().strip()
            if chave:
                return chave
        chave = secrets.token_hex(32)
        with open(caminho, 'w', encoding='utf-8') as arquivo:
            arquivo.write(chave)
        return chave
    except OSError:
        # Último recurso: chave aleatória por execução
        return secrets.token_hex(32)


def _configurar_logging(app):
    """Configura log em arquivo com rotação (funciona também no executável)."""
    os.makedirs(app.instance_path, exist_ok=True)
    log_dir = os.path.join(app.instance_path, 'logs')
    os.makedirs(log_dir, exist_ok=True)

    if not app.logger.handlers:
        handler = RotatingFileHandler(
            os.path.join(log_dir, 'caixa_nsg.log'),
            maxBytes=2 * 1024 * 1024,
            backupCount=5,
            encoding='utf-8',
        )
        handler.setFormatter(logging.Formatter(
            '%(asctime)s [%(levelname)s] %(message)s'
        ))
        app.logger.addHandler(handler)

    app.logger.setLevel(logging.INFO)


# =========================================================
#           CONTROLE DE TENTATIVAS DE LOGIN
# =========================================================
_tentativas_login = {}
_tentativas_lock = threading.Lock()
MAX_TENTATIVAS_LOGIN = 5
BLOQUEIO_LOGIN_SEGUNDOS = 15 * 60


def create_app():
    """
    Função factory para criar a aplicação Flask
    """
    # Permite que o executável (tray_app) guarde o banco ao lado do .exe,
    # em vez de dentro da pasta temporária do PyInstaller.
    instance_dir = os.environ.get('CAIXA_NSG_INSTANCE_DIR')
    if instance_dir:
        os.makedirs(instance_dir, exist_ok=True)
        app = Flask(__name__, instance_path=os.path.abspath(instance_dir))
    else:
        app = Flask(__name__)
    
    # =========================================================
    # CONFIGURAÇÕES PARA REDE MULTI-PDV
    # =========================================================
    # SECRET_KEY via variável de ambiente ou arquivo local (nunca fixa no código)
    app.config['SECRET_KEY'] = _carregar_secret_key(app)

    # SQLite com WAL mode para suportar leituras simultâneas de múltiplos PDVs
    app.config['SQLALCHEMY_DATABASE_URI'] = os.environ.get(
        'CAIXA_NSG_DATABASE_URL', 'sqlite:///loja.db'
    )
    app.config['SQLALCHEMY_TRACK_MODIFICATIONS'] = False

    # Pool de conexões: permite múltiplas conexões simultâneas sem timeout
    app.config['SQLALCHEMY_ENGINE_OPTIONS'] = {
        'connect_args': {
            'check_same_thread': False,   # Permite uso em múltiplas threads
            'timeout': 30,                # Aguarda até 30s se o banco estiver ocupado
        },
        'pool_size': 10,                  # Conexões simultâneas no pool
        'max_overflow': 20,               # Conexões extras em pico
        'pool_timeout': 30,               # Timeout para obter conexão do pool
        'pool_recycle': 1800,             # Recicla conexões a cada 30 min
        'pool_pre_ping': True,            # Verifica conexão antes de usar
    }

    # Sessão permanente por 8 horas (turno de trabalho)
    from datetime import timedelta
    app.config['PERMANENT_SESSION_LIFETIME'] = timedelta(hours=8)
    app.config['SESSION_COOKIE_HTTPONLY'] = True
    app.config['SESSION_COOKIE_SAMESITE'] = 'Lax'
    # Ative CAIXA_NSG_HTTPS=1 quando o sistema for servido por HTTPS
    app.config['SESSION_COOKIE_SECURE'] = os.environ.get('CAIXA_NSG_HTTPS', '').lower() in ('1', 'true', 'sim')

    # Limite de upload (16 MB) — evita arquivos gigantes derrubarem o servidor
    app.config['MAX_CONTENT_LENGTH'] = 16 * 1024 * 1024

    _configurar_logging(app)
    
    # --- CONFIGURAÇÕES DE UPLOAD ---
    # Caminho absoluto para salvar os arquivos
    UPLOAD_FOLDER_ABS = os.path.join(app.root_path, UPLOAD_FOLDER_REL)
    app.config['UPLOAD_FOLDER'] = UPLOAD_FOLDER_ABS
    app.config['UPLOAD_FOLDER_REL'] = UPLOAD_FOLDER_REL # Salva o relativo para usar nos templates
    
    # Cria o diretório de uploads se não existir
    os.makedirs(app.config['UPLOAD_FOLDER'], exist_ok=True)
    # -------------------------------

    # Inicializações
    db.init_app(app)

    # Ativa WAL mode no SQLite ao criar conexão (melhora concorrência multi-PDV)
    from sqlalchemy import event
    from sqlalchemy.engine import Engine
    import sqlite3

    @event.listens_for(Engine, 'connect')
    def set_sqlite_pragma(dbapi_connection, connection_record):
        if isinstance(dbapi_connection, sqlite3.Connection):
            cursor = dbapi_connection.cursor()
            cursor.execute('PRAGMA journal_mode=WAL')    # Write-Ahead Logging
            cursor.execute('PRAGMA synchronous=NORMAL')  # Balanço velocidade/segurança
            cursor.execute('PRAGMA cache_size=-64000')   # Cache de 64MB
            cursor.execute('PRAGMA foreign_keys=ON')     # Integridade referencial
            cursor.execute('PRAGMA busy_timeout=30000')  # 30s de espera em lock
            cursor.close()

    # =========================================================
    #           PÁGINAS DE ERRO AMIGÁVEIS
    # =========================================================
    @app.errorhandler(413)
    def arquivo_muito_grande(_erro):
        flash('Arquivo muito grande. O limite é de 16 MB.', 'danger')
        return redirect(_referrer_interno() or url_for('produtos_importar')), 303

    @app.errorhandler(404)
    def pagina_nao_encontrada(_erro):
        return render_template('erro.html', codigo=404,
                               mensagem='Página não encontrada.'), 404

    @app.errorhandler(500)
    def erro_interno(erro):
        app.logger.exception('Erro interno em %s: %s', request.path, erro)
        db.session.rollback()
        return render_template('erro.html', codigo=500,
                               mensagem='Ocorreu um erro interno. Tente novamente.'), 500

    return app

# Cria a aplicação
app = create_app()

# Configuração do Flask-Login
login_manager = LoginManager()
login_manager.init_app(app)
login_manager.login_view = 'login'
login_manager.login_message = 'Por favor, faça login para acessar esta página.'

@login_manager.user_loader
def load_user(user_id):
    """Carrega o usuário a partir do ID na sessão"""
    try:
        usuario = db.session.get(Usuario, int(user_id))
    except (TypeError, ValueError):
        return None
    # Usuário desativado perde o acesso imediatamente
    if usuario and not usuario.ativo:
        return None
    return usuario

# =============================================================================
# FUNÇÃO AUXILIAR PARA VERIFICAR CAIXA ABERTO
# =============================================================================

def get_caixa_aberto():
    """Retorna se o caixa está aberto para o usuário atual"""
    if not current_user.is_authenticated:
        return False, None
    
    movimento_atual = MovimentoCaixa.query.filter_by(
        usuario_id=current_user.id, 
        status='aberto'
    ).first()
    
    return movimento_atual is not None, movimento_atual

# =============================================================================
# ROTAS DE AUTENTICAÇÃO
# =============================================================================

@app.route('/')
def index():
    """Página inicial - redireciona para login ou dashboard"""
    if current_user.is_authenticated:
        # Se for admin, vai pro dashboard
        if current_user.is_admin():
            return redirect(url_for('dashboard'))
        # Se for caixa, vai direto pras vendas
        return redirect(url_for('vendas'))
    return redirect(url_for('login'))

@app.route('/login', methods=['GET', 'POST'])
def login():
    """
    Rota para login de usuários
    """
    # Se o usuário já está logado, redireciona para o dashboard
    if current_user.is_authenticated:
        if current_user.is_admin():
            return redirect(url_for('dashboard'))
        return redirect(url_for('vendas'))
    
    if request.method == 'POST':
        email = (request.form.get('email') or '').strip().lower()
        senha = request.form.get('senha') or ''

        chave_tentativa = f"{request.remote_addr}|{email}"
        agora = _time.time()
        with _tentativas_lock:
            # Evita crescimento indefinido do dicionário em execuções longas
            if len(_tentativas_login) > 1000:
                expirados = [
                    chave for chave, dados in _tentativas_login.items()
                    if agora - dados['inicio'] >= BLOQUEIO_LOGIN_SEGUNDOS
                ]
                for chave in expirados:
                    _tentativas_login.pop(chave, None)

            registro = _tentativas_login.get(chave_tentativa)
            if (registro and registro['falhas'] >= MAX_TENTATIVAS_LOGIN
                    and agora - registro['inicio'] < BLOQUEIO_LOGIN_SEGUNDOS):
                restante = int((BLOQUEIO_LOGIN_SEGUNDOS - (agora - registro['inicio'])) / 60) + 1
                flash(f'Muitas tentativas de login. Tente novamente em ~{restante} minuto(s).', 'danger')
                return render_template('login.html'), 429

        # Busca usuário pelo email
        usuario = Usuario.query.filter_by(email=email, ativo=True).first()
        
        # Verifica se usuário existe e senha está correta
        if usuario and usuario.check_senha(senha):
            with _tentativas_lock:
                _tentativas_login.pop(chave_tentativa, None)

            login_user(usuario)
            session.permanent = True

            # Redireciona apenas para caminhos internos (evita open redirect)
            next_page = request.args.get('next')
            if _url_interna_segura(next_page):
                return redirect(next_page)
            
            if current_user.is_admin():
                return redirect(url_for('dashboard'))
            else:
                return redirect(url_for('vendas'))
        else:
            with _tentativas_lock:
                registro = _tentativas_login.get(chave_tentativa)
                if not registro or agora - registro['inicio'] >= BLOQUEIO_LOGIN_SEGUNDOS:
                    _tentativas_login[chave_tentativa] = {'inicio': agora, 'falhas': 1}
                else:
                    registro['falhas'] += 1
            flash('Email ou senha incorretos!', 'danger')
    
    return render_template('login.html')

@app.route('/logout')
@login_required
def logout():
    """Rota para logout do usuário"""
    logout_user()
    flash('Logout realizado com sucesso!', 'info')
    return redirect(url_for('login'))

# =============================================================================
# MIDDLEWARES E FUNÇÕES AUXILIARES
# =============================================================================

def get_config(chave, default=''):
    conf = Configuracao.query.filter_by(chave=chave).first()
    return conf.valor if conf else default

def set_config(chave, valor):
    conf = Configuracao.query.filter_by(chave=chave).first()
    if conf:
        conf.valor = str(valor)
    else:
        conf = Configuracao(chave=chave, valor=str(valor))
        db.session.add(conf)
    db.session.commit()


# =============================================================================
#        PIX ONLINE - MERCADO PAGO (CHECKOUT API ORDERS)
# =============================================================================
# Documentação usada:
# https://www.mercadopago.com.br/developers/pt/docs/checkout-api-orders/payment-integration/websites/pix
#
# Fluxo:
#   1. O PDV chama /api/pix/criar com os itens do carrinho.
#   2. O servidor cria uma "order" no Mercado Pago e devolve o QR Code.
#   3. O PDV consulta /api/pix/<referencia>/status até o pagamento ser aprovado.
#   4. Somente quando aprovado a venda, os itens e a baixa de estoque são gravados.
# =============================================================================

MP_API_BASE = os.environ.get('MP_API_BASE', 'https://api.mercadopago.com').rstrip('/')
_MP_TIMEOUT = float(os.environ.get('MP_TIMEOUT', '15') or 15)

# Status de pagamento considerados aprovados no Orders API.
PIX_STATUS_APROVADO = {'processed'}
# Status finais em que não existe mais cobrança em aberto.
PIX_STATUS_ENCERRADO = {'canceled', 'expired', 'refunded', 'failed'}

# Evita que duas requisições simultâneas (polling + webhook) criem a venda
# duas vezes para o mesmo PIX. O SQLite já serializa escritas, mas o lock
# garante a idempotência também dentro do processo.
_pix_lock = threading.Lock()


def _mp_config(chave, env=None, default=''):
    """Lê uma configuração do Mercado Pago (variável de ambiente tem prioridade)."""
    if env:
        valor_env = os.environ.get(env)
        if valor_env:
            return valor_env.strip()
    return (get_config(f'mp_{chave}', default) or '').strip()


def _mp_access_token():
    return _mp_config('access_token', 'MP_ACCESS_TOKEN')


def _mp_mascarar(valor):
    """Mostra apenas os 4 últimos caracteres de uma credencial."""
    valor = (valor or '').strip()
    if not valor:
        return ''
    if len(valor) <= 4:
        return '••••'
    return '••••' + valor[-4:]


def _mp_payer_email():
    """E-mail do pagador exigido pelo Mercado Pago na criação da order."""
    return (_mp_config('payer_email', 'MP_PAYER_EMAIL')
            or 'pagamentos@loja.local')


def _mp_webhook_secret():
    return _mp_config('webhook_secret', 'MP_WEBHOOK_SECRET')


def _mp_expiracao_pix():
    """Duração ISO-8601 da cobrança PIX (mínimo 30 min, máximo 30 dias)."""
    bruto = _mp_config('pix_expiracao_min', 'MP_PIX_EXPIRACAO_MIN', '30')
    try:
        minutos = int(float(bruto))
    except (TypeError, ValueError):
        minutos = 30
    minutos = max(30, min(minutos, 30 * 24 * 60))
    return f'PT{minutos}M', minutos


def _pix_online_ativo():
    """PIX online exige token configurado e a opção ativada pelo administrador."""
    ativo = (_mp_config('pix_ativo', 'MP_PIX_ATIVO', 'False') or '').lower()
    return bool(_mp_access_token()) and ativo in ('1', 'true', 'sim', 'on')


def _mp_requisicao(metodo, caminho, corpo=None, chave_idempotencia=None):
    """Executa uma chamada autenticada à API do Mercado Pago."""
    token = _mp_access_token()
    if not token:
        raise FalhaPix('PIX online não configurado. Informe o Access Token do Mercado Pago nas Configurações.')
    if requests is None:
        raise FalhaPix("Biblioteca 'requests' não instalada. Execute: pip install -r requirements.txt")

    cabecalhos = {
        'Authorization': f'Bearer {token}',
        'Accept': 'application/json',
    }
    if corpo is not None:
        cabecalhos['Content-Type'] = 'application/json'
    if chave_idempotencia:
        cabecalhos['X-Idempotency-Key'] = chave_idempotencia

    try:
        resposta = requests.request(
            metodo,
            f'{MP_API_BASE}{caminho}',
            json=corpo,
            headers=cabecalhos,
            timeout=_MP_TIMEOUT,
        )
    except Exception as erro:
        app.logger.warning('Falha de comunicação com Mercado Pago: %s', erro)
        raise FalhaPix('Não foi possível falar com o Mercado Pago. Verifique a internet e tente novamente.')

    if resposta.status_code >= 400:
        detalhe = ''
        codigos = []
        try:
            dados = resposta.json()
        except ValueError:
            dados = None
        if isinstance(dados, dict):
            detalhe = str(dados.get('message') or dados.get('error') or '').strip()
            causas = dados.get('cause') or dados.get('causes') or dados.get('errors') or []
            if isinstance(causas, list):
                partes = []
                for causa in causas:
                    if isinstance(causa, dict):
                        codigo = str(causa.get('code') or '').strip()
                        if codigo:
                            codigos.append(codigo)
                        texto = (causa.get('description') or causa.get('message')
                                 or causa.get('code'))
                        if texto:
                            partes.append(str(texto))
                if not detalhe:
                    detalhe = '; '.join(partes)
        if 'invalid_credentials' in codigos:
            detalhe = (
                'O Access Token foi recusado. A Orders API do Mercado Pago não '
                'aceita credenciais que começam com TEST-. Use as credenciais de '
                'PRODUÇÃO de um usuário de teste (sandbox) ou as credenciais de '
                'produção da sua conta real.'
            )
        if not detalhe:
            detalhe = (resposta.text or '')[:200].strip()
        app.logger.warning(
            'Mercado Pago %s %s respondeu %s: %s',
            metodo, caminho, resposta.status_code, detalhe
        )
        raise FalhaPix(
            f'Mercado Pago recusou a cobrança ({resposta.status_code}). '
            f'{detalhe or "Verifique as credenciais e tente novamente."}'
        )

    try:
        return resposta.json()
    except ValueError:
        raise FalhaPix('O Mercado Pago devolveu uma resposta inválida.')


def _mp_extrair_pagamento(order):
    """Normaliza os campos de uma order do Mercado Pago."""
    order = order or {}
    pagamentos = (order.get('transactions') or {}).get('payments') or []
    pagamento = pagamentos[0] if pagamentos else {}
    metodo = pagamento.get('payment_method') or {}
    return {
        'order_id': order.get('id'),
        'status': order.get('status'),
        'status_detalhe': order.get('status_detail'),
        'payment_status': pagamento.get('status'),
        'payment_status_detail': pagamento.get('status_detail'),
        'qr_code': metodo.get('qr_code'),
        'qr_code_base64': metodo.get('qr_code_base64'),
        'ticket_url': metodo.get('ticket_url'),
    }


def _pix_atualizar_registro(pagamento, info):
    """Copia os dados retornados pelo Mercado Pago para o registro local."""
    if info.get('order_id'):
        pagamento.order_id = str(info['order_id'])[:64]

    status = info.get('status') or ''
    if status:
        pagamento.status_mp = status[:30]
    detalhe = info.get('status_detalhe') or info.get('payment_status_detail') or ''
    if detalhe:
        pagamento.status_detalhe = str(detalhe)[:40]
    if info.get('qr_code'):
        pagamento.qr_code = info['qr_code']
    if info.get('qr_code_base64'):
        pagamento.qr_code_base64 = info['qr_code_base64']
    if info.get('ticket_url'):
        pagamento.ticket_url = str(info['ticket_url'])[:500]
    if info.get('status') not in PIX_STATUS_ENCERRADO:
        pagamento.erro = None


def _pix_encerrar_local(pagamento):
    """Encerra a cobrança somente no banco, sem depender do Mercado Pago."""
    pagamento.status_mp = 'canceled'
    pagamento.status_detalhe = 'canceled'
    pagamento.qr_code = None
    pagamento.qr_code_base64 = None
    db.session.commit()


def _pix_estornar_venda(venda):
    """
    Estorna no Mercado Pago o valor PIX de uma venda cancelada.

    Devolve um resumo do estorno, ou ``None`` quando a venda não teve PIX
    online. Levanta ``FalhaPix`` quando o estorno não pode ser confirmado,
    para que a venda não seja cancelada sem devolver o dinheiro ao cliente.
    """
    pagamento = PagamentoPix.query.filter_by(venda_id=venda.id).first()
    if not pagamento:
        return None

    rateio = _pagamento_pix_do_registro(pagamento)
    resumo = {
        'referencia': pagamento.referencia,
        'valor': _money(rateio['valor_pix']),
        'ja_estornado': False,
        'sem_cobranca': False,
    }

    if not pagamento.order_id:
        # PIX manual (QR estático): não existe cobrança online para estornar.
        resumo['sem_cobranca'] = True
        return resumo

    if pagamento.status_mp == 'refunded':
        resumo['ja_estornado'] = True
        return resumo

    try:
        order = _mp_requisicao(
            'POST',
            f'/v1/orders/{pagamento.order_id}/refund',
            chave_idempotencia=f'{pagamento.referencia}-refund'
        )
        info = _mp_extrair_pagamento(order)
    except FalhaPix as erro:
        # Pode ser um estorno repetido (idempotência) ou já concluído antes;
        # confirma o estado atual da order antes de desistir.
        try:
            info = _mp_extrair_pagamento(
                _mp_requisicao('GET', f'/v1/orders/{pagamento.order_id}')
            )
        except FalhaPix:
            raise erro

        if 'refunded' not in (info.get('status'), info.get('payment_status')):
            raise erro
        resumo['ja_estornado'] = True

    _pix_atualizar_registro(pagamento, info)
    if (info.get('status') == 'refunded'
            or info.get('payment_status') == 'refunded'
            or pagamento.status_mp == 'refunded'):
        pagamento.status_mp = 'refunded'
        pagamento.status_detalhe = 'refunded'
    return resumo


def _estorno_venda_info(venda):
    """Resumo do PIX e do estorno para o comprovante de cancelamento."""
    pagamento = PagamentoPix.query.filter_by(venda_id=venda.id).first()
    valor_venda_pix = _money(venda.valor_pix)
    info = {
        'pagamento': pagamento,
        'online': False,
        'valor_pix': valor_venda_pix,
        'valor_estorno': 0.0,
        'estornado': False,
        'referencia': None,
        'order_id': None,
        'data_estorno': None,
        'mensagem': '',
    }

    if not pagamento:
        if valor_venda_pix > 0.009:
            info['mensagem'] = (
                'PIX manual (sem cobrança online): nenhum estorno automático foi '
                'realizado.'
            )
        return info

    rateio = _pagamento_pix_do_registro(pagamento)
    info.update({
        'online': bool(pagamento.order_id),
        'valor_pix': _money(rateio['valor_pix']),
        'referencia': pagamento.referencia,
        'order_id': pagamento.order_id,
    })
    if pagamento.order_id:
        info['valor_estorno'] = _money(rateio['valor_pix'])

    if pagamento.status_mp == 'refunded':
        info['estornado'] = True
        info['data_estorno'] = pagamento.atualizado_em
        info['mensagem'] = 'PIX estornado automaticamente no Mercado Pago.'
    elif pagamento.order_id:
        info['mensagem'] = (
            'Estorno automático não realizado. O valor do PIX deve ser devolvido '
            'manualmente no Mercado Pago.'
        )
    else:
        info['mensagem'] = 'PIX sem cobrança online: devolver o valor manualmente.'
    return info


def _pix_resposta(pagamento, venda=None, erro=None):
    """Monta o JSON devolvido ao PDV sobre uma cobrança PIX."""
    pago = bool(pagamento.venda_id)
    return {
        'referencia': pagamento.referencia,
        'status': 'finalizado' if pago else pagamento.status_mp,
        'status_detalhe': pagamento.status_detalhe,
        'valor_total': pagamento.valor_total,
        'pago': pago,
        'venda_id': pagamento.venda_id,
        'numero_venda': venda.numero_venda if venda else None,
        'erro': erro or pagamento.erro,
        'qr_code': None if pago else pagamento.qr_code,
        'qr_code_base64': None if pago else pagamento.qr_code_base64,
        'ticket_url': None if pago else pagamento.ticket_url,
        'expira_em': pagamento.expira_em.isoformat() if pagamento.expira_em else None,
    }


def _id_orcamento_origem(valor):
    try:
        return int(valor) if valor else None
    except (TypeError, ValueError):
        return None


def _pagamento_pix_normalizado(dados, valor_total):
    """
    Valida o rateio do PIX (integral ou múltiplo) e devolve os valores finais.

    No modo 'multiplo' o Mercado Pago cobra somente a parte informada em
    ``valor_pix``; o restante (dinheiro/cartão) já foi recebido no caixa.
    """
    forma = (dados.get('forma_pagamento') or 'pix').strip().lower()
    if forma not in ('pix', 'multiplo'):
        raise DadosInvalidos('Forma de pagamento inválida para PIX online.')

    dinheiro = _money(dados.get('valor_dinheiro', 0) or 0)
    cartao = _money(dados.get('valor_cartao', 0) or 0)
    pix = _money(dados.get('valor_pix', 0) or 0)

    if forma == 'pix':
        return {
            'forma_pagamento': 'pix',
            'valor_dinheiro': 0.0,
            'valor_cartao': 0.0,
            'valor_pix': valor_total,
            'valor_pago': valor_total,
            'troco': 0.0,
        }

    if dinheiro < 0 or cartao < 0 or pix < 0:
        raise DadosInvalidos('Os valores de pagamento não podem ser negativos.')
    if pix <= 0:
        raise DadosInvalidos('O valor do PIX deve ser maior que zero.')
    if pix > valor_total + 0.01:
        raise DadosInvalidos('O valor do PIX não pode ser maior que o total da venda.')

    valor_pago = _money(dinheiro + cartao + pix)
    if valor_pago < valor_total - 0.01:
        raise DadosInvalidos('A soma dos múltiplos valores é insuficiente.')
    troco = _money(valor_pago - valor_total)
    if troco > dinheiro + 0.01:
        raise DadosInvalidos('O troco não pode ser maior que o valor pago em dinheiro.')

    return {
        'forma_pagamento': 'multiplo',
        'valor_dinheiro': dinheiro,
        'valor_cartao': cartao,
        'valor_pix': pix,
        'valor_pago': valor_pago,
        'troco': troco,
    }


def _pagamento_pix_do_registro(pagamento):
    """Recupera o rateio salvo; bancos antigos/valores inválidos caem no PIX integral."""
    valor_total = _money(pagamento.valor_total)
    padrao = {
        'forma_pagamento': 'pix',
        'valor_dinheiro': 0.0,
        'valor_cartao': 0.0,
        'valor_pix': valor_total,
        'valor_pago': valor_total,
        'troco': 0.0,
    }

    if not getattr(pagamento, 'pagamento_json', None):
        return padrao
    try:
        dados = json.loads(pagamento.pagamento_json)
    except (TypeError, ValueError):
        return padrao
    if not isinstance(dados, dict):
        return padrao

    forma = dados.get('forma_pagamento')
    if forma not in ('pix', 'multiplo'):
        return padrao

    dinheiro = _money(dados.get('valor_dinheiro', 0) or 0)
    cartao = _money(dados.get('valor_cartao', 0) or 0)
    pix = _money(dados.get('valor_pix', 0) or 0)
    valor_pago = _money(dinheiro + cartao + pix)

    if pix <= 0 or valor_pago < valor_total - 0.01:
        return padrao
    troco = _money(valor_pago - valor_total)
    if troco > dinheiro + 0.01:
        return padrao

    return {
        'forma_pagamento': forma,
        'valor_dinheiro': dinheiro,
        'valor_cartao': cartao,
        'valor_pix': pix,
        'valor_pago': valor_pago,
        'troco': troco,
    }


def _pix_finalizar_venda(pagamento):
    """
    Cria a venda definitiva de um PIX aprovado.

    A venda, a baixa de estoque e os movimentos são gravados em uma única
    transação. Se algo falhar (por exemplo, estoque esgotado), nada é gravado
    e o erro é registrado na cobrança para conferência manual.
    """
    pagamento_id = pagamento.id
    with _pix_lock:
        # Recarrega para evitar duplicidade entre polling e webhook.
        db.session.expire_all()
        pagamento = db.session.get(PagamentoPix, pagamento_id)
        if not pagamento:
            raise DadosInvalidos('Cobrança PIX não encontrada.')
        if pagamento.venda_id:
            return db.session.get(Venda, pagamento.venda_id)

        try:
            itens_salvos = json.loads(pagamento.itens_json or '[]')
        except (TypeError, ValueError):
            itens_salvos = []
        if not isinstance(itens_salvos, list) or not itens_salvos:
            raise DadosInvalidos('Cobrança PIX sem itens válidos.')

        itens = []
        for item in itens_salvos:
            if not isinstance(item, dict):
                raise DadosInvalidos('Itens da cobrança PIX inválidos.')
            try:
                produto = db.session.get(Produto, int(item.get('id')))
                quantidade = int(item.get('quantidade'))
            except (TypeError, ValueError):
                raise DadosInvalidos('Itens da cobrança PIX inválidos.')
            if not produto or quantidade <= 0:
                raise DadosInvalidos('Produto da cobrança PIX não encontrado.')
            itens.append((produto, quantidade))

        # Mantém os preços do momento da cobrança (o valor já foi pago).
        itens_venda_db = []
        valor_calculado = 0.0
        for produto, quantidade in itens:
            preco = _money(produto.preco_venda)
            subtotal = _money(preco * quantidade)
            valor_calculado = _money(valor_calculado + subtotal)
            itens_venda_db.append(ItemVenda(
                produto_id=produto.id,
                quantidade=quantidade,
                preco_unitario=preco,
                subtotal=subtotal
            ))

        valor_total = _money(pagamento.valor_total)
        if abs(valor_calculado - valor_total) > 0.01:
            app.logger.warning(
                'PIX %s: valor cobrado %.2f difere do preço atual %.2f',
                pagamento.referencia, valor_total, valor_calculado
            )

        rateio = _pagamento_pix_do_registro(pagamento)

        nova_venda = Venda(
            numero_venda=_gerar_numero_venda('V'),
            valor_total=valor_total,
            valor_pago=rateio['valor_pago'],
            troco=rateio['troco'],
            valor_dinheiro=rateio['valor_dinheiro'],
            valor_cartao=rateio['valor_cartao'],
            valor_pix=rateio['valor_pix'],
            forma_pagamento=rateio['forma_pagamento'],
            status='finalizada',
            usuario_id=pagamento.usuario_id
        )
        nova_venda.itens = itens_venda_db

        # Baixa atômica de estoque (mesma regra da venda presencial).
        for produto, quantidade in itens:
            resultado = db.session.execute(
                update(Produto)
                .where(
                    Produto.id == produto.id,
                    Produto.ativo.is_(True),
                    Produto.estoque_atual >= quantidade
                )
                .values(estoque_atual=Produto.estoque_atual - quantidade)
            )
            if resultado.rowcount != 1:
                raise DadosInvalidos(
                    f'PIX aprovado, mas o estoque de {produto.nome} acabou. '
                    'Faça o estorno do pagamento no Mercado Pago.'
                )

        # Converte orçamento de origem, se pertencer ao mesmo operador.
        if pagamento.orcamento_origem_id:
            orcamento = db.session.get(Venda, pagamento.orcamento_origem_id)
            if (orcamento and orcamento.status == 'orcamento'
                    and orcamento.usuario_id == pagamento.usuario_id):
                orcamento.status = 'aprovado'

        db.session.add(nova_venda)
        db.session.flush()

        for item in itens_venda_db:
            db.session.add(MovimentoEstoque(
                produto_id=item.produto_id,
                quantidade=item.quantidade,
                tipo_movimento='saida',
                usuario_id=pagamento.usuario_id,
                referencia_id=nova_venda.id,
                observacao=f'Venda {nova_venda.numero_venda} (PIX online)'
            ))

        pagamento.venda_id = nova_venda.id
        pagamento.status_mp = 'processed'
        pagamento.status_detalhe = 'accredited'
        pagamento.erro = None
        db.session.commit()
        return nova_venda


def _validar_assinatura_webhook():
    """
    Valida o cabeçalho x-signature do Mercado Pago (HMAC SHA-256).

    Se nenhum segredo estiver configurado, a validação é ignorada para não
    impedir testes iniciais. Em produção recomenda-se sempre configurar.
    """
    segredo = _mp_webhook_secret()
    if not segredo:
        return True

    assinatura = request.headers.get('x-signature', '')
    request_id = request.headers.get('x-request-id', '')
    data_id = (request.args.get('data.id') or request.args.get('data_id') or '').lower()

    ts = hash_recebido = None
    for parte in assinatura.split(','):
        chave, _, valor = parte.partition('=')
        chave = chave.strip()
        valor = valor.strip()
        if chave == 'ts':
            ts = valor
        elif chave == 'v1':
            hash_recebido = valor
    if not ts or not hash_recebido:
        return False

    partes = []
    if data_id:
        partes.append(f'id:{data_id}')
    if request_id:
        partes.append(f'request-id:{request_id}')
    partes.append(f'ts:{ts}')
    manifesto = ';'.join(partes) + ';'

    calculado = hmac.new(
        segredo.encode('utf-8'),
        manifesto.encode('utf-8'),
        hashlib.sha256
    ).hexdigest()
    return hmac.compare_digest(calculado, hash_recebido)

@app.context_processor
def inject_context():
    """
    Injeta variáveis em todos os templates
    """
    caixa_aberto = False
    movimento_atual = None
    
    if current_user.is_authenticated:
        caixa_aberto, movimento_atual = get_caixa_aberto()
    
    # ===========================================================
    #           CORREÇÃO DE FUSO (VISUAL)
    # ===========================================================
    # Voltando para datetime.now() para usar a HORA LOCAL
    orcamento_ativo = get_config('orcamento_ativo', 'True') == 'True'
    
    # Configurações dinâmicas de Logo e Cupom
    logo_empresa = get_config('logo_empresa', 'images/logo_empresa.png')
    cupom_linha1 = get_config('cupom_linha1', 'Paróquia Nossa Senhora das Graças,')
    cupom_linha2 = get_config('cupom_linha2', 'Pirambu')
    cupom_linha3 = get_config('cupom_linha3', 'Rua Nossa Senhora das Graças, 255')
    cupom_linha4 = get_config('cupom_linha4', 'CNPJ: 07.210.925/0014-20')
    
    return dict(
        caixa_aberto=caixa_aberto,
        movimento_atual=movimento_atual,
        now=datetime.now(), # <-- CORRIGIDO
        orcamento_ativo=orcamento_ativo,
        pix_online_ativo=_pix_online_ativo(),
        logo_empresa=logo_empresa,
        cupom_linha1=cupom_linha1,
        cupom_linha2=cupom_linha2,
        cupom_linha3=cupom_linha3,
        cupom_linha4=cupom_linha4
    )
    # ===========================================================

# =============================================================================
# ROTAS PRINCIPAIS
# =============================================================================

# =============================================================================
#           INÍCIO DA ROTA MODIFICADA (DASHBOARD)
# =============================================================================
@app.route('/dashboard')
@login_required
def dashboard():
    """
    Dashboard principal do sistema (Apenas Admin)
    """
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    # ===========================================================
    #           CORREÇÃO DE FUSO (Usar HORA LOCAL)
    # ===========================================================
    # Estatísticas para o dashboard
    hoje = date.today() # CORRIGIDO (era datetime.utcnow().date())
    
    # Total vendido hoje
    # Usando func.date para comparar apenas a data
    vendas_hoje = Venda.query.filter(
        db.func.date(Venda.data_venda) == hoje,
        Venda.status == 'finalizada'
    ).all()
    total_hoje = sum(venda.valor_total for venda in vendas_hoje)
    
    # Quantidade de produtos com estoque baixo
    estoque_baixo = Produto.query.filter(
        Produto.estoque_atual <= Produto.estoque_minimo,
        Produto.ativo == True
    ).count()
    
    # Total de produtos ativos
    total_produtos = Produto.query.filter_by(ativo=True).count()
    
    # Movimento de caixa atual (do admin logado)
    caixa_aberto, movimento_atual = get_caixa_aberto()
    
    # Buscar caixas esquecidos
    # (Compara a data de abertura local com o início do dia local)
    hoje_meia_noite_local = datetime.combine(hoje, time.min) # CORRIGIDO
    caixas_esquecidos = MovimentoCaixa.query.filter(
        MovimentoCaixa.status == 'aberto',
        MovimentoCaixa.data_abertura < hoje_meia_noite_local
    ).order_by(MovimentoCaixa.data_abertura.desc()).all()
    # ===========================================================
    #           FIM DA CORREÇÃO DE FUSO
    # ===========================================================
    
    # Status de todos os caixas
    status_caixas = []
    operadores = Usuario.query.filter(
        Usuario.perfil.in_(['caixa', 'admin']),
        Usuario.ativo == True
    ).order_by(Usuario.nome).all()

    for op in operadores:
        ultimo_movimento = MovimentoCaixa.query.filter_by(usuario_id=op.id).order_by(MovimentoCaixa.data_abertura.desc()).first()
        
        if ultimo_movimento:
            diferenca = 0.0
            saldo_esperado = 0.0
            saldo_final_informado = 0.0
            mostrar_diferenca = False
            
            # Se o último movimento está fechado, calcula a diferença
            if ultimo_movimento.status == 'fechado':
                
                # 1. Busca todas as vendas finalizadas do período
                vendas_periodo = Venda.query.filter(
                    Venda.data_venda >= ultimo_movimento.data_abertura,
                    Venda.data_venda <= ultimo_movimento.data_fechamento, 
                    Venda.usuario_id == op.id,
                    Venda.status == 'finalizada'
                ).all()
                
                # 2. Soma apenas o valor_dinheiro (abatendo troco)
                total_vendas_dinheiro = sum((venda.valor_dinheiro - venda.troco) for venda in vendas_periodo)
                
                # 3. Calcula o saldo esperado (Dinheiro)
                #    (Saldo Inicial + Vendas em Dinheiro)
                saldo_esperado = (ultimo_movimento.saldo_inicial or 0) + total_vendas_dinheiro

                # Pega o saldo que foi informado no fechamento
                saldo_final_informado = ultimo_movimento.saldo_final or 0
                
                # Calcula a diferença
                diferenca = saldo_final_informado - saldo_esperado

                # Verifica se a diferença é (praticamente) zero.
                if abs(diferenca) > 0.001:
                    mostrar_diferenca = True
            
            status_caixas.append({
                'nome': op.nome,
                'status': ultimo_movimento.status,
                'data': ultimo_movimento.data_fechamento if ultimo_movimento.status == 'fechado' else ultimo_movimento.data_abertura,
                'diferenca': diferenca,
                'saldo_esperado': saldo_esperado, 
                'saldo_informado': saldo_final_informado,
                'mostrar_diferenca': mostrar_diferenca
            })
        else:
            # Operador nunca abriu um caixa
            status_caixas.append({
                'nome': op.nome,
                'status': 'nunca_aberto',
                'data': None,
                'diferenca': 0.0,
                'saldo_esperado': 0.0,
                'saldo_informado': 0.0,
                'mostrar_diferenca': False
            })

    return render_template('dashboard.html',
                         total_hoje=total_hoje,
                         estoque_baixo=estoque_baixo,
                         total_produtos=total_produtos,
                         movimento_atual=movimento_atual,
                         caixas_esquecidos=caixas_esquecidos,
                         status_caixas=status_caixas,
                         pix_pendencias=PagamentoPix.query.filter(
                             PagamentoPix.venda_id.is_(None),
                             PagamentoPix.status_mp == 'pago_sem_estoque'
                         ).order_by(PagamentoPix.criado_em.desc()).all())
# =============================================================================
#           FIM DA ROTA MODIFICADA (DASHBOARD)
# =============================================================================

# =============================================================================
# ROTAS DE CONFIGURAÇÕES GERAIS
# =============================================================================

@app.route('/config/toggle_orcamento', methods=['POST'])
@login_required
def toggle_orcamento():
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))
        
    atual = get_config('orcamento_ativo', 'True') == 'True'
    novo_valor = 'False' if atual else 'True'
    set_config('orcamento_ativo', novo_valor)
    
    status_texto = "Ativado" if novo_valor == 'True' else "Desativado"
    flash(f'Módulo de Orçamento {status_texto} com sucesso!', 'success')
    return redirect(url_for('dashboard'))

@app.route('/configuracoes', methods=['GET', 'POST'])
@login_required
def configuracoes():
    """Rota para configurações gerais do sistema (Apenas Admin)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))
        
    if request.method == 'POST':
        cupom_linha1 = request.form.get('cupom_linha1', '').strip()
        cupom_linha2 = request.form.get('cupom_linha2', '').strip()
        cupom_linha3 = request.form.get('cupom_linha3', '').strip()
        cupom_linha4 = request.form.get('cupom_linha4', '').strip()
        
        set_config('cupom_linha1', cupom_linha1)
        set_config('cupom_linha2', cupom_linha2)
        set_config('cupom_linha3', cupom_linha3)
        set_config('cupom_linha4', cupom_linha4)

        # ---------------------------------------------------------------
        #   PIX ONLINE (MERCADO PAGO)
        # ---------------------------------------------------------------
        # Campos secretos só são sobrescritos quando o admin digita algo.
        # Deixar em branco mantém o valor atual.
        if request.form.get('mp_limpar_credenciais'):
            set_config('mp_access_token', '')
            set_config('mp_public_key', '')
            set_config('mp_webhook_secret', '')
            set_config('mp_pix_ativo', 'False')
            flash('Credenciais do Mercado Pago removidas. O PIX online foi desativado.', 'warning')
        else:
            for chave in ('mp_access_token', 'mp_public_key', 'mp_webhook_secret'):
                valor = request.form.get(chave, '').strip()
                if valor:
                    set_config(chave, valor)

            set_config('mp_pix_ativo', 'True' if request.form.get('mp_pix_ativo') else 'False')

            email_pagador = request.form.get('mp_payer_email', '').strip()
            if email_pagador:
                try:
                    email_pagador = _email_valido(email_pagador)
                    set_config('mp_payer_email', email_pagador)
                except DadosInvalidos:
                    flash('E-mail do pagador PIX inválido. O valor anterior foi mantido.', 'warning')

            expiracao = request.form.get('mp_pix_expiracao_min', '').strip()
            if expiracao:
                try:
                    minutos = max(30, min(int(float(expiracao)), 30 * 24 * 60))
                    set_config('mp_pix_expiracao_min', str(minutos))
                except (TypeError, ValueError):
                    flash('Tempo de expiração do PIX inválido. Use minutos (mínimo 30).', 'warning')
        
        # Lógica de Upload do Logo da Empresa
        if 'logo_file' in request.files:
            file = request.files['logo_file']
            if file and file.filename != '':
                ext = file.filename.rsplit('.', 1)[1].lower() if '.' in file.filename else ''
                if ext in {'png', 'jpg', 'jpeg', 'gif', 'webp', 'ico'}:
                    logo_dir = os.path.join(app.root_path, 'static/images')
                    os.makedirs(logo_dir, exist_ok=True)
                    
                    timestamp = int(datetime.now().timestamp())
                    filename = f"logo_config_{timestamp}.{ext}"
                    file_path = os.path.join(logo_dir, filename)
                    
                    # Remover logos customizados antigos
                    for existing_file in os.listdir(logo_dir):
                        if existing_file.startswith('logo_config_'):
                            try:
                                os.remove(os.path.join(logo_dir, existing_file))
                            except Exception:
                                pass
                                
                    file.save(file_path)
                    set_config('logo_empresa', f"images/{filename}")
                else:
                    flash('Extensão de imagem para o logo não permitida. Use PNG, JPG, JPEG, WEBP, GIF ou ICO.', 'danger')
                    
        if _mp_access_token().upper().startswith('TEST-'):
            flash(
                'Atenção: o Access Token salvo começa com TEST- e será recusado pela '
                'Orders API do Mercado Pago. Use as credenciais de PRODUÇÃO de um '
                'usuário de teste (sandbox) ou as credenciais de produção reais.',
                'warning'
            )

        flash('Configurações atualizadas com sucesso!', 'success')
        return redirect(url_for('configuracoes'))
        
    return render_template(
        'configuracoes.html',
        mp_token_mascarado=_mp_mascarar(_mp_access_token()),
        mp_public_key_mascarada=_mp_mascarar(_mp_config('public_key', 'MP_PUBLIC_KEY')),
        mp_webhook_secret_mascarado=_mp_mascarar(_mp_webhook_secret()),
        mp_payer_email=_mp_config('payer_email', 'MP_PAYER_EMAIL'),
        mp_pix_expiracao_min=_mp_expiracao_pix()[1],
        mp_pix_ativo=_mp_config('pix_ativo', 'MP_PIX_ATIVO', 'False').lower() in ('1', 'true', 'sim', 'on'),
        mp_token_via_env=bool(os.environ.get('MP_ACCESS_TOKEN')),
        mp_token_teste=_mp_access_token().upper().startswith('TEST-'),
        mp_pix_disponivel=_pix_online_ativo()
    )

# =============================================================================
# ROTAS DO MÓDULO DE CAIXA
# =============================================================================

@app.route('/caixa/abrir', methods=['GET', 'POST'])
@login_required
def abrir_caixa():
    """
    Rota para abertura de caixa
    """
    # Verifica se já existe caixa aberto
    caixa_aberto, movimento_atual = get_caixa_aberto()
    
    if caixa_aberto:
        flash('Já existe um caixa aberto!', 'warning')
        return redirect(url_for('vendas'))
    
    if request.method == 'POST':
        try:
            saldo_inicial = _decimal(request.form.get('saldo_inicial'), 'Saldo Inicial')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return render_template('abrir_caixa.html')

        if saldo_inicial < 0:
            flash('O saldo inicial não pode ser negativo.', 'danger')
            return render_template('abrir_caixa.html')
        
        # Cria novo movimento de caixa (models.py usará datetime.now() por padrão)
        novo_caixa = MovimentoCaixa(
            saldo_inicial=_money(saldo_inicial),
            usuario_id=current_user.id,
            status='aberto'
        )
        
        db.session.add(novo_caixa)
        db.session.commit()
        
        flash('Caixa aberto com sucesso!', 'success')
        return redirect(url_for('vendas'))
    
    return render_template('abrir_caixa.html')


# =============================================================================
#           INÍCIO DA ROTA MODIFICADA (FECHAR CAIXA)
# =============================================================================
@app.route('/caixa/fechar', methods=['GET', 'POST'])
@login_required
def fechar_caixa():
    """
    Rota para fechamento de caixa
    """
    # Busca caixa aberto
    caixa_aberto, movimento_atual = get_caixa_aberto()
    
    if not caixa_aberto:
        flash('Não há caixa aberto para fechar!', 'warning')
        if current_user.is_admin():
            return redirect(url_for('dashboard'))
        else:
            return redirect(url_for('vendas'))
    
    # --- LÓGICA DO MÉTODO POST (Onde o fechamento ocorre) ---
    if request.method == 'POST':
        try:
            saldo_final = _decimal(request.form.get('saldo_final'), 'Saldo Final')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return redirect(url_for('fechar_caixa'))

        if saldo_final < 0:
            flash('O saldo final contado não pode ser negativo.', 'danger')
            return redirect(url_for('fechar_caixa'))

        saldo_final = _money(saldo_final)
        # ===========================================================
        #           CORREÇÃO DE FUSO (Usar HORA LOCAL)
        # ===========================================================
        # 1. Define o momento exato do fechamento UMA VEZ (em HORA LOCAL)
        momento_fechamento = datetime.now() # CORRIGIDO (era utcnow)
        
        # 2. Calcula total de vendas do período ATÉ O MOMENTO DO FECHAMENTO (LOCAL)
        vendas_periodo_post = Venda.query.filter(
            Venda.data_venda >= movimento_atual.data_abertura, 
            Venda.data_venda <= momento_fechamento, # <-- Correto
            Venda.usuario_id == current_user.id,
            Venda.status == 'finalizada'
        ).all()
        # ===========================================================
        #           FIM DA CORREÇÃO DE FUSO
        # ===========================================================
        
        # (O total de vendas para o flash message pode ser o geral)
        total_vendas_geral = sum(venda.valor_total for venda in vendas_periodo_post)
        
        # Atualiza movimento de caixa
        movimento_atual.data_fechamento = momento_fechamento
        movimento_atual.saldo_final = saldo_final
        movimento_atual.status = 'fechado'
        
        db.session.commit()
        
        flash(f'Caixa fechado com sucesso! Total de vendas: R$ {total_vendas_geral:.2f}', 'success')
        if current_user.is_admin():
            return redirect(url_for('dashboard'))
        else:
            return redirect(url_for('vendas'))
    
    # --- LÓGICA DO MÉTODO GET (Apenas para exibir a tela) ---
    # Calcula estatísticas para exibir no fechamento
    
    # Query base das vendas no período (abertura local até agora local)
    query_vendas = Venda.query.filter(
        Venda.data_venda >= movimento_atual.data_abertura,
        Venda.data_venda <= datetime.now(), # Filtra até o momento atual
        Venda.usuario_id == current_user.id,
        Venda.status == 'finalizada'
    )
    
    # 1. Total de Vendas (para o JavaScript e contagem)
    vendas_periodo_get = query_vendas.all()
    total_vendas_count = len(vendas_periodo_get)

    # 2. Agrupa os totais pelas novas colunas
    vendas_agrupadas = db.session.query(
        func.sum(Venda.valor_dinheiro - Venda.troco).label('dinheiro'),
        func.sum(Venda.valor_cartao).label('cartao'),
        func.sum(Venda.valor_pix).label('pix')
    ).filter(
        Venda.data_venda >= movimento_atual.data_abertura,
        Venda.data_venda <= datetime.now(), # Filtra até o momento atual
        Venda.usuario_id == current_user.id,
        Venda.status == 'finalizada'
    ).first()

    # Prepara o dicionário de totais
    totais = {
        'dinheiro': float(vendas_agrupadas.dinheiro or 0.0),
        'cartao': float(vendas_agrupadas.cartao or 0.0),
        'pix': float(vendas_agrupadas.pix or 0.0),
        'total_geral': 0.0
    }
    totais['total_geral'] = totais['dinheiro'] + totais['cartao'] + totais['pix']

    # O 'saldo_esperado' é o (Saldo Inicial + Vendas em Dinheiro)
    # O 'total_vendas' (para o script JS) deve ser apenas o de dinheiro
    saldo_esperado_dinheiro = movimento_atual.saldo_inicial + totais['dinheiro']
    
    return render_template('fechar_caixa.html',
                         caixa_aberto=movimento_atual,
                         totais=totais, # Enviando o dict de totais
                         saldo_esperado_dinheiro=saldo_esperado_dinheiro,
                         total_vendas_dinheiro=totais['dinheiro'], # Para o JS
                         total_vendas_count=total_vendas_count)
# =============================================================================
#           FIM DA ROTA MODIFICADA (FECHAR CAIXA)
# =============================================================================

@app.route('/caixa/forcar_fechamento/<int:movimento_id>', methods=['POST'])
@login_required
def forcar_fechamento_caixa(movimento_id):
    """Permite ao administrador fechar um caixa esquecido de outro operador."""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    movimento = db.session.get(MovimentoCaixa, movimento_id)
    if not movimento or movimento.status != 'aberto':
        flash('Caixa não encontrado ou já fechado.', 'warning')
        return redirect(url_for('dashboard'))

    momento_fechamento = datetime.now()
    vendas_periodo = Venda.query.filter(
        Venda.data_venda >= movimento.data_abertura,
        Venda.data_venda <= momento_fechamento,
        Venda.usuario_id == movimento.usuario_id,
        Venda.status == 'finalizada'
    ).all()
    total_dinheiro = sum((venda.valor_dinheiro - venda.troco) for venda in vendas_periodo)
    saldo_esperado = _money((movimento.saldo_inicial or 0) + total_dinheiro)

    # O admin pode informar o saldo contado; se não informar, usa o esperado
    saldo_informado = request.form.get('saldo_final')
    try:
        saldo_final = _decimal(saldo_informado, 'Saldo Final') if saldo_informado not in (None, '') else saldo_esperado
        if saldo_final < 0:
            raise DadosInvalidos('O saldo final não pode ser negativo.')
        saldo_final = _money(saldo_final)
    except DadosInvalidos as erro:
        flash(str(erro), 'danger')
        return redirect(url_for('dashboard'))

    try:
        movimento.data_fechamento = momento_fechamento
        movimento.saldo_final = saldo_final
        movimento.status = 'fechado'
        db.session.commit()
        app.logger.warning(
            'Admin %s forçou o fechamento do caixa %s do operador %s (esperado %.2f, informado %.2f)',
            current_user.email, movimento.id, movimento.usuario.nome, saldo_esperado, saldo_final
        )
        flash(
            f'Caixa de {movimento.usuario.nome} fechado pelo administrador. '
            f'Saldo esperado: R$ {saldo_esperado:.2f} | Informado: R$ {saldo_final:.2f}',
            'warning'
        )
    except Exception as erro:
        db.session.rollback()
        app.logger.exception('Erro ao forçar fechamento do caixa %s: %s', movimento_id, erro)
        flash('Não foi possível fechar o caixa. Tente novamente.', 'danger')

    return redirect(url_for('dashboard'))


# =============================================================================
# ROTAS DO MENU (ADMIN E PDV)
# =============================================================================

# --- INÍCIO GERENCIAMENTO DE PRODUTOS (CRUD) ---

@app.route('/produtos')
@login_required
def produtos():
    """Rota para gerenciamento de produtos (apenas admin)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))
    
    # AGORA BUSCA OS PRODUTOS PARA LISTAR
    produtos_lista = Produto.query.order_by(Produto.id).all()
    # Renderiza o novo template 'produtos.html' (que será uma lista)
    return render_template('produtos.html', produtos=produtos_lista)


@app.route('/produtos/novo', methods=['GET', 'POST'])
@login_required
def produtos_novo():
    """Rota para criar novo produto"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    if request.method == 'POST':
        try:
            codigo_barras = _texto(request.form.get('codigo_barras'), 'Código de Barras', obrigatorio=True, max_len=50)
            nome = _texto(request.form.get('nome'), 'Nome', obrigatorio=True, max_len=200)
            preco_venda = _decimal(request.form.get('preco_venda'), 'Preço de Venda')
            preco_custo = _decimal(request.form.get('preco_custo'), 'Preço de Custo', padrao=0)
            estoque_atual = _inteiro(request.form.get('estoque_atual'), 'Estoque Atual', padrao=0)
            estoque_minimo = _inteiro(request.form.get('estoque_minimo'), 'Estoque Mínimo', padrao=0)

            if preco_venda < 0 or preco_custo < 0:
                raise DadosInvalidos('Os preços não podem ser negativos.')
            if estoque_atual < 0 or estoque_minimo < 0:
                raise DadosInvalidos('Os estoques não podem ser negativos.')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return render_template('produto_form.html', produto=request.form)
        
        # Verifica se o código de barras já existe
        if Produto.query.filter_by(codigo_barras=codigo_barras).first():
            flash('Este código de barras já está cadastrado.', 'danger')
            # Retorna o formulário com os dados preenchidos
            return render_template('produto_form.html', produto=request.form)

        novo_produto = Produto(
            codigo_barras=codigo_barras,
            nome=nome,
            descricao=request.form.get('descricao'),
            preco_venda=_money(preco_venda),
            preco_custo=_money(preco_custo),
            categoria=request.form.get('categoria'),
            estoque_atual=estoque_atual,
            estoque_minimo=estoque_minimo,
            ativo=True
            # O model usará datetime.now() para data_criacao
        )
        
        # --- Lógica de Upload da Imagem ---
        if 'imagem' in request.files:
            file = request.files['imagem']
            if file and file.filename != '' and allowed_file(file.filename):
                filename = secure_filename(f"{codigo_barras}_{file.filename}")
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                file.save(file_path)
                # Salva o caminho *relativo* no banco
                novo_produto.imagem_url = os.path.join(app.config['UPLOAD_FOLDER_REL'], filename).replace("\\", "/")
        # -----------------------------------
        
        try:
            db.session.add(novo_produto)
            db.session.flush()

            # Registra entrada inicial se estoque > 0
            if novo_produto.estoque_atual > 0:
                db.session.add(MovimentoEstoque(
                    produto_id=novo_produto.id,
                    quantidade=novo_produto.estoque_atual,
                    tipo_movimento='entrada',
                    usuario_id=current_user.id,
                    observacao='Cadastro inicial'
                ))

            db.session.commit()
        except Exception as erro:
            db.session.rollback()
            app.logger.exception('Erro ao cadastrar produto: %s', erro)
            flash('Não foi possível cadastrar o produto. Verifique os dados e tente novamente.', 'danger')
            return render_template('produto_form.html', produto=request.form)
            
        flash('Produto criado com sucesso!', 'success')
        return redirect(url_for('produtos'))

    # Método GET: exibe o formulário vazio
    return render_template('produto_form.html')


@app.route('/produtos/editar/<int:id>', methods=['GET', 'POST'])
@login_required
def produtos_editar(id):
    """Rota para editar um produto existente"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    produto = db.session.get(Produto, id) # Usando a nova sintaxe
    if not produto:
        flash('Produto não encontrado.', 'danger')
        return redirect(url_for('produtos'))

    if request.method == 'POST':
        # Pega os dados do formulário
        try:
            codigo_barras_novo = _texto(request.form.get('codigo_barras'), 'Código de Barras', obrigatorio=True, max_len=50)
            nome_novo = _texto(request.form.get('nome'), 'Nome', obrigatorio=True, max_len=200)
            preco_venda = _decimal(request.form.get('preco_venda'), 'Preço de Venda')
            preco_custo = _decimal(request.form.get('preco_custo'), 'Preço de Custo', padrao=0)
            novo_estoque = _inteiro(request.form.get('estoque_atual'), 'Estoque Atual', padrao=0)
            estoque_minimo = _inteiro(request.form.get('estoque_minimo'), 'Estoque Mínimo', padrao=0)

            if preco_venda < 0 or preco_custo < 0:
                raise DadosInvalidos('Os preços não podem ser negativos.')
            if novo_estoque < 0 or estoque_minimo < 0:
                raise DadosInvalidos('Os estoques não podem ser negativos.')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return render_template('produto_form.html', produto=produto)

        # Salva estoque antigo antes de modificar
        estoque_antigo = produto.estoque_atual
        
        # Verifica se o código de barras foi alterado e se o novo já existe
        if codigo_barras_novo != produto.codigo_barras and Produto.query.filter_by(codigo_barras=codigo_barras_novo).first():
             flash('Este código de barras já pertence a outro produto.', 'danger')
             return render_template('produto_form.html', produto=produto)

        produto.codigo_barras = codigo_barras_novo
        produto.nome = nome_novo
        produto.descricao = request.form.get('descricao')
        produto.preco_venda = _money(preco_venda)
        produto.preco_custo = _money(preco_custo)
        produto.categoria = request.form.get('categoria')
        produto.estoque_atual = novo_estoque
        produto.estoque_minimo = estoque_minimo
        # O model usará datetime.now() para data_atualizacao (onupdate)

        # --- Lógica de Upload da Imagem ---
        if 'imagem' in request.files:
            file = request.files['imagem']
            if file and file.filename != '' and allowed_file(file.filename):
                imagem_antiga = produto.imagem_url

                filename = secure_filename(f"{produto.codigo_barras}_{file.filename}")
                file_path = os.path.join(app.config['UPLOAD_FOLDER'], filename)
                file.save(file_path)
                produto.imagem_url = os.path.join(app.config['UPLOAD_FOLDER_REL'], filename).replace("\\", "/")

                # Remove a imagem antiga para não acumular arquivos órfãos
                if imagem_antiga and imagem_antiga.startswith(UPLOAD_FOLDER_REL):
                    caminho_antigo = os.path.join(app.root_path, imagem_antiga)
                    if os.path.abspath(caminho_antigo) != os.path.abspath(file_path):
                        try:
                            if os.path.exists(caminho_antigo):
                                os.remove(caminho_antigo)
                        except OSError:
                            pass
        # -----------------------------------

        try:
            db.session.flush()

            # Verifica se houve alteração no estoque
            if novo_estoque != estoque_antigo:
                diferenca = novo_estoque - estoque_antigo
                db.session.add(MovimentoEstoque(
                    produto_id=produto.id,
                    quantidade=abs(diferenca),
                    tipo_movimento='entrada' if diferenca > 0 else 'saida',
                    usuario_id=current_user.id,
                    observacao='Ajuste manual de estoque'
                ))

            db.session.commit()
        except Exception as erro:
            db.session.rollback()
            app.logger.exception('Erro ao editar produto %s: %s', id, erro)
            flash('Não foi possível atualizar o produto. Tente novamente.', 'danger')
            return render_template('produto_form.html', produto=produto)

        flash('Produto atualizado com sucesso!', 'success')
        return redirect(url_for('produtos'))

    # Método GET: exibe o formulário preenchido com dados do produto
    return render_template('produto_form.html', produto=produto)


@app.route('/produtos/deletar/<int:id>', methods=['POST'])
@login_required
def produtos_deletar(id):
    """Rota para deletar (desativar) um produto"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    produto = db.session.get(Produto, id) # Usando a nova sintaxe
    if not produto:
        flash('Produto não encontrado.', 'danger')
        return redirect(url_for('produtos'))

    try:
        # Em vez de deletar, desativamos
        produto.ativo = False
        db.session.commit()
        flash(f'Produto "{produto.nome}" foi desativado.', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Não foi possível remover o produto. Erro: {str(e)}', 'danger')

    return redirect(url_for('produtos'))

# =============================================================================
#           INÍCIO DA NOVA ROTA (IMPORTAR EXCEL)
# =============================================================================
@app.route('/produtos/importar', methods=['GET', 'POST'])
@login_required
def produtos_importar():
    """Rota para importar produtos de um arquivo .xlsx"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    if request.method == 'POST':
        # Verifica se o arquivo foi enviado
        if 'arquivo_excel' not in request.files:
            flash('Nenhum arquivo selecionado.', 'danger')
            return redirect(request.url)
        
        file = request.files['arquivo_excel']
        
        # Verifica se o nome do arquivo é válido
        if file.filename == '':
            flash('Nenhum arquivo selecionado.', 'danger')
            return redirect(request.url)

        # Verifica a extensão
        if file and file.filename.lower().endswith('.xlsx'):
            try:
                df = pd.read_excel(file)

                if len(df) > 5000:
                    flash('A planilha possui mais de 5.000 linhas. Divida o arquivo antes de importar.', 'danger')
                    return redirect(url_for('produtos_importar'))

                # Verifica as colunas obrigatórias
                colunas_necessarias = ['codigo_barras', 'nome', 'preco_venda', 'preco_custo']
                if not all(col in df.columns for col in colunas_necessarias):
                    flash('Arquivo faltando colunas obrigatórias. Verifique o cabeçalho.', 'danger')
                    return redirect(url_for('produtos_importar'))

                sucessos = 0
                erros_existentes = 0
                pulados_vazios = 0
                erros_linhas = []
                codigos_no_arquivo = set()

                # Itera sobre o DataFrame
                for index, row in df.iterrows():
                    linha = int(index) + 2
                    cod_barras = _normalizar_codigo_barras(row.get('codigo_barras'))

                    # Pula linha se o código de barras for vazio
                    if not cod_barras:
                        pulados_vazios += 1
                        continue

                    if cod_barras in codigos_no_arquivo:
                        erros_linhas.append(f'linha {linha}: código {cod_barras} duplicado no arquivo')
                        continue
                    codigos_no_arquivo.add(cod_barras)

                    # Verifica se o produto já existe
                    if Produto.query.filter_by(codigo_barras=cod_barras).first():
                        erros_existentes += 1
                        continue

                    try:
                        # Cada linha usa um SAVEPOINT: uma linha inválida não
                        # desfaz as linhas já importadas.
                        with db.session.begin_nested():
                            nome = _texto(row.get('nome'), 'Nome', obrigatorio=True, max_len=200)
                            preco_venda = _decimal(row.get('preco_venda'), 'Preço de Venda')
                            preco_custo = _decimal(row.get('preco_custo'), 'Preço de Custo', padrao=0)
                            estoque_atual = _inteiro(row.get('estoque_atual'), 'Estoque Atual', padrao=0)
                            estoque_minimo = _inteiro(row.get('estoque_minimo'), 'Estoque Mínimo', padrao=0)

                            if preco_venda < 0 or preco_custo < 0:
                                raise DadosInvalidos('preços negativos não são permitidos')
                            if estoque_atual < 0 or estoque_minimo < 0:
                                raise DadosInvalidos('estoques negativos não são permitidos')

                            descricao = '' if pd.isna(row.get('descricao')) else str(row.get('descricao')).strip()
                            categoria = '' if pd.isna(row.get('categoria')) else str(row.get('categoria')).strip()

                            novo_produto = Produto(
                                codigo_barras=cod_barras,
                                nome=nome,
                                preco_venda=_money(preco_venda),
                                preco_custo=_money(preco_custo),
                                estoque_atual=estoque_atual,
                                estoque_minimo=estoque_minimo,
                                descricao=descricao,
                                categoria=categoria,
                                ativo=True
                            )
                            db.session.add(novo_produto)
                            db.session.flush()  # Gera o ID antes do commit

                            if novo_produto.estoque_atual > 0:
                                db.session.add(MovimentoEstoque(
                                    produto_id=novo_produto.id,
                                    quantidade=novo_produto.estoque_atual,
                                    tipo_movimento='entrada',
                                    usuario_id=current_user.id,
                                    observacao='Importação por lote'
                                ))

                        sucessos += 1
                    except (DadosInvalidos, ValueError, TypeError) as erro:
                        erros_linhas.append(f'linha {linha}: {erro}')
                    except Exception as erro:
                        erros_linhas.append(f'linha {linha}: erro inesperado ({erro})')

                # Commita todas as linhas válidas
                db.session.commit()

                mensagem = (
                    f'Importação concluída: {sucessos} produtos cadastrados, '
                    f'{erros_existentes} já existiam, '
                    f'{pulados_vazios} linhas sem código e '
                    f'{len(erros_linhas)} linhas com erro.'
                )
                flash(mensagem, 'success' if not erros_linhas else 'warning')

                if erros_linhas:
                    detalhe = '; '.join(erros_linhas[:10])
                    if len(erros_linhas) > 10:
                        detalhe += f' ... (+{len(erros_linhas) - 10} erros)'
                    flash(f'Detalhes dos erros: {detalhe}', 'danger')

                return redirect(url_for('produtos'))

            except Exception as e:
                db.session.rollback()
                app.logger.exception('Erro ao importar planilha: %s', e)
                flash(f'Erro ao processar o arquivo: {e}. Verifique as colunas e os tipos de dados.', 'danger')
                return redirect(url_for('produtos_importar'))

        else:
            flash('Formato de arquivo inválido. Por favor, envie um arquivo .xlsx', 'danger')
            return redirect(request.url)

    # Método GET
    return render_template('produto_importar.html')
# =============================================================================
#           FIM DA NOVA ROTA
# =============================================================================

# --- FIM GERENCIAMENTO DE PRODUTOS ---


# --- INÍCIO GERENCIAMENTO DE USUÁRIOS (CRUD) ---

@app.route('/usuarios')
@login_required
def usuarios():
    """Rota para gerenciamento de usuários (apenas admin)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))
    
    usuarios_lista = Usuario.query.order_by(Usuario.nome).all()
    return render_template('usuarios.htm', usuarios=usuarios_lista)

@app.route('/usuarios/novo', methods=['GET', 'POST'])
@login_required
def usuarios_novo():
    """Rota para criar novo usuário"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    if request.method == 'POST':
        try:
            nome = _texto(request.form.get('nome'), 'Nome', obrigatorio=True, max_len=100)
            email = _email_valido(request.form.get('email'))
            senha = request.form.get('senha') or ''
            perfil = _texto(request.form.get('perfil'), 'Perfil', obrigatorio=True)

            if perfil not in ('admin', 'caixa'):
                raise DadosInvalidos('Perfil inválido. Escolha "Administrador" ou "Caixa".')
            if not senha:
                raise DadosInvalidos('A senha é obrigatória para novos usuários.')
            if len(senha) < 6:
                raise DadosInvalidos('A senha deve ter pelo menos 6 caracteres.')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return render_template('usuario_form.htm',
                                   nome=request.form.get('nome'),
                                   email=request.form.get('email'),
                                   perfil=request.form.get('perfil'))

        # Verifica se o email já existe
        if Usuario.query.filter_by(email=email).first():
            flash('Este email já está cadastrado.', 'danger')
            return render_template('usuario_form.htm', 
                                 nome=nome, email=email, perfil=perfil)

        novo_usuario = Usuario(
            nome=nome,
            email=email,
            perfil=perfil,
            ativo=True
            # O model usará datetime.now() para data_criacao
        )
        novo_usuario.set_senha(senha)
        
        try:
            db.session.add(novo_usuario)
            db.session.commit()
        except Exception as erro:
            db.session.rollback()
            app.logger.exception('Erro ao criar usuário: %s', erro)
            flash('Não foi possível criar o usuário. Tente novamente.', 'danger')
            return render_template('usuario_form.htm', nome=nome, email=email, perfil=perfil)
        
        flash('Usuário criado com sucesso!', 'success')
        return redirect(url_for('usuarios'))

    # Método GET: exibe o formulário vazio
    return render_template('usuario_form.htm')


@app.route('/usuarios/editar/<int:id>', methods=['GET', 'POST'])
@login_required
def usuarios_editar(id):
    """Rota para editar um usuário existente"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    usuario = db.session.get(Usuario, id) # Usando a nova sintaxe
    if not usuario:
        flash('Usuário não encontrado.', 'danger')
        return redirect(url_for('usuarios'))

    if request.method == 'POST':
        # Pega os dados do formulário
        try:
            nome_novo = _texto(request.form.get('nome'), 'Nome', obrigatorio=True, max_len=100)
            email_novo = _email_valido(request.form.get('email'))
            perfil_novo = _texto(request.form.get('perfil'), 'Perfil', obrigatorio=True)
            senha = request.form.get('senha') or ''

            if perfil_novo not in ('admin', 'caixa'):
                raise DadosInvalidos('Perfil inválido. Escolha "Administrador" ou "Caixa".')
            if senha and len(senha) < 6:
                raise DadosInvalidos('A nova senha deve ter pelo menos 6 caracteres.')
            # Impede que o admin logado retire o próprio acesso administrativo
            if usuario.id == current_user.id and perfil_novo != 'admin':
                raise DadosInvalidos('Você não pode remover seu próprio perfil de administrador.')
        except DadosInvalidos as erro:
            flash(str(erro), 'danger')
            return render_template('usuario_form.htm', usuario=usuario)

        usuario.nome = nome_novo
        
        # Verifica se o email foi alterado e se o novo email já existe
        if email_novo != usuario.email and Usuario.query.filter_by(email=email_novo).first():
             flash('Este email já pertence a outro usuário.', 'danger')
             return render_template('usuario_form.htm', usuario=usuario)

        usuario.email = email_novo
        usuario.perfil = perfil_novo

        # Atualiza a senha APENAS se o campo não estiver vazio
        if senha:
            usuario.set_senha(senha)
            flash('Usuário e senha atualizados com sucesso!', 'success')
        else:
            flash('Usuário atualizado com sucesso (senha mantida)!', 'success')

        try:
            db.session.commit()
        except Exception as erro:
            db.session.rollback()
            app.logger.exception('Erro ao editar usuário %s: %s', id, erro)
            flash('Não foi possível atualizar o usuário. Tente novamente.', 'danger')
            return render_template('usuario_form.htm', usuario=usuario)

        return redirect(url_for('usuarios'))

    # Método GET: exibe o formulário preenchido com dados do usuário
    return render_template('usuario_form.htm', usuario=usuario)


@app.route('/usuarios/deletar/<int:id>', methods=['POST'])
@login_required
def usuarios_deletar(id):
    """Rota para deletar (desativar) um usuário"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    usuario = db.session.get(Usuario, id) # Usando a nova sintaxe
    if not usuario:
        flash('Usuário não encontrado.', 'danger')
        return redirect(url_for('usuarios'))

    # Impede o admin de se auto-deletar
    if usuario.id == current_user.id:
        flash('Você não pode deletar sua própria conta de administrador!', 'danger')
        return redirect(url_for('usuarios'))

    try:
        # Em vez de deletar, é uma boa prática desativar
        usuario.ativo = False
        db.session.commit()
        flash(f'Usuário "{usuario.nome}" foi desativado.', 'success')

    except Exception as e:
        db.session.rollback()
        flash(f'Não foi possível remover o usuário. Erro: {str(e)}', 'danger')

    return redirect(url_for('usuarios'))

# --- FIM GERENCIAMENTO DE USUÁRIOS ---


@app.route('/vendas')
@login_required
def vendas():
    """Rota para PDV de vendas"""
    caixa_aberto, movimento_atual = get_caixa_aberto()
    
    if not caixa_aberto:
        flash('É necessário abrir o caixa primeiro!', 'warning')
        return redirect(url_for('abrir_caixa'))
    
    # O template 'vendas.html' agora cuida da busca de produtos via API
    return render_template('vendas.html')

# =============================================================================
# ROTA DE RELATÓRIOS (ATUALIZADA)
# =============================================================================
@app.route('/relatorios')
@login_required
def relatorios():
    """Rota para relatórios (Apenas Admin)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    # --- Lógica de Filtro de Data ---
    data_inicio_str = request.args.get('inicio')
    data_fim_str = request.args.get('fim')
    
    # --- Lógica de Filtro de Caixa (Usuário) ---
    caixa_id_str = request.args.get('caixa_id', '0') # '0' significa "Todos"
    caixa_selecionado = 0
    try:
        caixa_selecionado = int(caixa_id_str)
    except (TypeError, ValueError):
        caixa_selecionado = 0 # Volta para "Todos" se o valor for inválido

    # --- Lógica de Filtro de Forma de Pagamento ---
    forma_pgto_selecionada = request.args.get('forma_pgto', 'todos') # 'todos' é o padrão

    # ===================================================================
    #           INÍCIO DA CORREÇÃO (PADRÃO DE 7 DIAS EM HORA LOCAL)
    # ===================================================================
    # Define o padrão (últimos 7 dias) se nenhuma data for fornecida
    hoje_local = date.today() # CORRIGIDO
    if not data_inicio_str:
        # Pega 6 dias atrás (para completar 7 dias)
        data_inicio_str = (hoje_local - timedelta(days=6)).strftime('%Y-%m-%d')
    if not data_fim_str:
        data_fim_str = hoje_local.strftime('%Y-%m-%d')
    # ===================================================================
    #            FIM DA CORREÇÃO (PADRÃO DE 7 DIAS EM HORA LOCAL)
    # ===================================================================

    try:
        # Converte as strings para objetos datetime (início do dia e fim do dia)
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
    except ValueError:
        flash('Formato de data inválido.', 'danger')
        # Se inválido, volta para o padrão de 7 dias LOCAL
        data_fim_dt_local = datetime.now().replace(hour=23, minute=59, second=59) # CORRIGIDO
        data_inicio_dt_local = (data_fim_dt_local - timedelta(days=6)).replace(hour=0, minute=0, second=0) # CORRIGIDO
        data_inicio_str = data_inicio_dt_local.strftime('%Y-%m-%d')
        data_fim_str = data_fim_dt_local.strftime('%Y-%m-%d')
        # Define os objetos de data/hora para a consulta
        data_inicio = data_inicio_dt_local
        data_fim = data_fim_dt_local


    # Busca todos os caixas (usuários) para o filtro dropdown
    caixas = Usuario.query.order_by(Usuario.nome).all()
    nome_filtro = "Geral (Todos os Caixas)"

    # --- 1. Consultas para o Sumário ---
    # Define o campo a ser somado baseado no filtro de pagamento
    if forma_pgto_selecionada == 'dinheiro':
        campo_soma = db.func.sum(Venda.valor_dinheiro - Venda.troco)
    elif forma_pgto_selecionada == 'cartao':
        campo_soma = db.func.sum(Venda.valor_cartao)
    elif forma_pgto_selecionada == 'pix':
        campo_soma = db.func.sum(Venda.valor_pix)
    else:
        campo_soma = db.func.sum(Venda.valor_total)

    query_sumario = db.session.query(
        db.func.count(Venda.id).label('num_vendas'),
        campo_soma.label('total_vendido')
    ).filter(
        Venda.status == 'finalizada',
        Venda.data_venda.between(data_inicio, data_fim)
    )
    
    # Aplica filtro de caixa se um específico foi selecionado
    if caixa_selecionado > 0:
        query_sumario = query_sumario.filter(Venda.usuario_id == caixa_selecionado)
        usuario_filtro = db.session.get(Usuario, caixa_selecionado)
        if usuario_filtro:
            nome_filtro = f"Caixa: {usuario_filtro.nome}"

    # Aplica filtro de forma de pagamento
    if forma_pgto_selecionada == 'dinheiro':
        query_sumario = query_sumario.filter(Venda.valor_dinheiro > 0)
    elif forma_pgto_selecionada == 'cartao':
        query_sumario = query_sumario.filter(Venda.valor_cartao > 0)
    elif forma_pgto_selecionada == 'pix':
        query_sumario = query_sumario.filter(Venda.valor_pix > 0)
    elif forma_pgto_selecionada == 'multiplo':
        query_sumario = query_sumario.filter(Venda.forma_pagamento == 'multiplo')

    sumario = query_sumario.first()

    # Cálculo do Ticket Médio
    total_vendido = sumario.total_vendido or 0
    num_vendas = sumario.num_vendas or 0
    ticket_medio = (total_vendido / num_vendas) if num_vendas > 0 else 0

    # --- 1.5. Consulta de Totais por Forma de Pagamento ---
    query_totais_pgto = db.session.query(
        db.func.sum(Venda.valor_dinheiro - Venda.troco).label('dinheiro'),
        db.func.sum(Venda.valor_cartao).label('cartao'),
        db.func.sum(Venda.valor_pix).label('pix')
    ).filter(
        Venda.status == 'finalizada',
        Venda.data_venda.between(data_inicio, data_fim)
    )
    if caixa_selecionado > 0:
        query_totais_pgto = query_totais_pgto.filter(Venda.usuario_id == caixa_selecionado)
    
    totais_pgto = query_totais_pgto.first()
    total_dinheiro = totais_pgto.dinheiro or 0
    total_cartao = totais_pgto.cartao or 0
    total_pix = totais_pgto.pix or 0

    # --- 2. Consulta de Produtos Mais Vendidos ---
    query_produtos = db.session.query(
        Produto.nome,
        Produto.codigo_barras,
        db.func.sum(ItemVenda.quantidade).label('total_quantidade'),
        db.func.sum(ItemVenda.subtotal).label('total_arrecadado')
    ).join(ItemVenda, ItemVenda.produto_id == Produto.id)\
     .join(Venda, Venda.id == ItemVenda.venda_id)\
     .filter(
        Venda.status == 'finalizada',
        Venda.data_venda.between(data_inicio, data_fim)
     )
    
    # Aplica filtro de caixa
    if caixa_selecionado > 0:
        query_produtos = query_produtos.filter(Venda.usuario_id == caixa_selecionado)

    # Aplica filtro de forma de pagamento
    if forma_pgto_selecionada == 'dinheiro':
        query_produtos = query_produtos.filter(Venda.valor_dinheiro > 0)
    elif forma_pgto_selecionada == 'cartao':
        query_produtos = query_produtos.filter(Venda.valor_cartao > 0)
    elif forma_pgto_selecionada == 'pix':
        query_produtos = query_produtos.filter(Venda.valor_pix > 0)
    elif forma_pgto_selecionada == 'multiplo':
        query_produtos = query_produtos.filter(Venda.forma_pagamento == 'multiplo')

    produtos_vendidos = query_produtos.group_by(Produto.id)\
                                      .order_by(db.func.sum(ItemVenda.quantidade).desc())\
                                      .limit(10)\
                                      .all()

    # --- 3. Consulta de Vendas (Detalhe Geral - Cupons) ---
    # Inclui as vendas canceladas para permitir consultar/reimprimir o cupom
    # e o comprovante de estorno. Os totais continuam considerando apenas as
    # vendas finalizadas.
    query_vendas = db.session.query(Venda).filter(
        Venda.status.in_(['finalizada', 'cancelada']),
        Venda.data_venda.between(data_inicio, data_fim)
    )
    
    # Aplica filtro de caixa
    if caixa_selecionado > 0:
        query_vendas = query_vendas.filter(Venda.usuario_id == caixa_selecionado)
        
    # Aplica filtro de forma de pagamento
    if forma_pgto_selecionada == 'dinheiro':
        query_vendas = query_vendas.filter(Venda.valor_dinheiro > 0)
    elif forma_pgto_selecionada == 'cartao':
        query_vendas = query_vendas.filter(Venda.valor_cartao > 0)
    elif forma_pgto_selecionada == 'pix':
        query_vendas = query_vendas.filter(Venda.valor_pix > 0)
    elif forma_pgto_selecionada == 'multiplo':
        query_vendas = query_vendas.filter(Venda.forma_pagamento == 'multiplo')

    vendas_detalhe = query_vendas.order_by(Venda.data_venda.desc()).all()


    return render_template('relatorios.html',
                         data_inicio=data_inicio_str,
                         data_fim=data_fim_str,
                         total_vendido=total_vendido,
                         num_vendas=num_vendas,
                         ticket_medio=ticket_medio,
                         total_dinheiro=total_dinheiro,
                         total_cartao=total_cartao,
                         total_pix=total_pix,
                         produtos_vendidos=produtos_vendidos,
                         vendas_detalhe=vendas_detalhe,
                         caixas=caixas, # Envia a lista de caixas para o filtro
                         caixa_selecionado=caixa_selecionado, # Envia o ID do caixa selecionado
                         nome_filtro=nome_filtro, # Envia o nome do filtro
                         forma_pgto_selecionada=forma_pgto_selecionada # Envia a forma de pgto
                         )


# =============================================================================
# NOVAS ROTAS DE AÇÃO EM RELATÓRIOS (CANCELAMENTO E ALTERAÇÃO DE PAGAMENTO)
# =============================================================================

@app.route('/venda/cancelar/<int:id>', methods=['POST'])
@login_required
def cancelar_venda(id):
    """Rota para cancelar uma venda e restaurar o estoque"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
    
    venda = db.session.get(Venda, id)
    if not venda:
        flash('Venda não encontrada.', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    if venda.status == 'cancelada':
        flash('Venda já está cancelada.', 'warning')
        return redirect(url_for('relatorios', **request.args.to_dict()))

    # O administrador pode confirmar o cancelamento mesmo se o estorno falhar
    # (por exemplo, em vendas de teste/sandbox). Nesse caso o PIX precisa ser
    # devolvido manualmente no painel do Mercado Pago.
    sem_estorno = str(request.form.get('sem_estorno', '')).lower() in ('1', 'true', 'sim', 'on')
    valor_pix = _money(venda.valor_pix)

    try:
        # PIX online: devolve o valor ao cliente antes de cancelar a venda.
        estorno = None if sem_estorno else _pix_estornar_venda(venda)

        # Restaurar estoque
        for item in venda.itens:
            produto = db.session.get(Produto, item.produto_id)
            if produto:
                produto.estoque_atual += item.quantidade
                
                # Registra devolução
                movimento = MovimentoEstoque(
                    produto_id=produto.id,
                    quantidade=item.quantidade,
                    tipo_movimento='devolucao',
                    usuario_id=current_user.id,
                    referencia_id=venda.id,
                    observacao=f'Cancelamento da Venda {venda.numero_venda}'
                )
                db.session.add(movimento)
                
        # Atualizar status da venda
        venda.status = 'cancelada'
        venda.data_cancelamento = datetime.now()
        db.session.commit()

        mensagem = f'Venda {venda.numero_venda} cancelada com sucesso. Estoque restaurado.'
        if sem_estorno:
            mensagem += (' Estorno do PIX NÃO realizado nesta operação: devolva o '
                         'valor manualmente no Mercado Pago.')
            app.logger.warning(
                'Venda %s cancelada sem estorno do PIX (confirmado pelo administrador).',
                venda.numero_venda
            )
            flash(mensagem, 'warning')
        elif estorno:
            if estorno['sem_cobranca']:
                mensagem += ' PIX manual: nenhum estorno automático foi realizado.'
                flash(mensagem, 'warning')
            else:
                extra = ' (já estava estornado)' if estorno['ja_estornado'] else ''
                mensagem += (f' PIX de R$ {estorno["valor"]:.2f} estornado'
                             f'{extra} no Mercado Pago.')
                flash(mensagem, 'success')
        elif valor_pix > 0.009:
            mensagem += (' PIX sem cobrança online: nenhum estorno automático foi '
                         'realizado; devolva o valor manualmente se necessário.')
            flash(mensagem, 'warning')
        else:
            flash(mensagem, 'success')

        # Abre o comprovante de cancelamento/estorno para impressão.
        filtros = request.args.to_dict()
        filtros.pop('imprimir', None)
        return redirect(url_for(
            'comprovante_cancelamento',
            venda_id=venda.id,
            imprimir=1,
            **filtros
        ))
    except FalhaPix as e:
        db.session.rollback()
        app.logger.warning(
            'Estorno PIX da venda %s não realizado: %s', venda.numero_venda, e
        )
        return render_template(
            'cancelar_venda.html',
            venda=venda,
            valor_pix=valor_pix,
            erro=str(e)
        ), 409
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao cancelar venda: {str(e)}', 'danger')
        
    return redirect(url_for('relatorios', **request.args.to_dict()))


@app.route('/venda/alterar_pagamento/<int:id>', methods=['POST'])
@login_required
def alterar_pagamento(id):
    """Rota para alterar a forma de pagamento de uma venda (apenas dinheiro, cartão e pix)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    nova_forma = request.form.get('nova_forma_pagamento')
    if nova_forma not in ['dinheiro', 'cartao', 'pix']:
        flash('Forma de pagamento inválida para alteração.', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    venda = db.session.get(Venda, id)
    if not venda:
        flash('Venda não encontrada.', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    if venda.status == 'cancelada':
        flash('Não é possível alterar a forma de pagamento de uma venda cancelada.', 'danger')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    if venda.forma_pagamento not in ['dinheiro', 'cartao', 'pix']:
        flash('Apenas vendas simples em dinheiro, cartão ou pix podem ter a forma de pagamento alterada.', 'warning')
        return redirect(url_for('relatorios', **request.args.to_dict()))
        
    try:
        venda.forma_pagamento = nova_forma
        
        # Zera todos os valores específicos de pagamento
        venda.valor_dinheiro = 0.0
        venda.valor_cartao = 0.0
        venda.valor_pix = 0.0
        venda.troco = 0.0
        
        venda.valor_pago = venda.valor_total
        
        if nova_forma == 'dinheiro':
            venda.valor_dinheiro = venda.valor_total
        elif nova_forma == 'cartao':
            venda.valor_cartao = venda.valor_total
        elif nova_forma == 'pix':
            venda.valor_pix = venda.valor_total

        db.session.commit()
        flash(f'Forma de pagamento da venda {venda.numero_venda} alterada para {nova_forma.title()} com sucesso.', 'success')
    except Exception as e:
        db.session.rollback()
        flash(f'Erro ao alterar pagamento: {str(e)}', 'danger')
        
    return redirect(url_for('relatorios', **request.args.to_dict()))
# --- NOVA ROTA PARA O CUPOM ---
@app.route('/venda/cupom/<int:venda_id>')
@login_required
def cupom_venda(venda_id):
    """
    Exibe o cupom (recibo) de uma venda finalizada para impressão.
    """
    venda = db.session.get(Venda, venda_id) # Usando a nova sintaxe
    if not venda:
        flash('Venda não encontrada.', 'danger')
        return redirect(url_for('dashboard'))
    
    # Verificação de segurança: Apenas o admin ou o operador que fez a venda podem vê-la
    if not current_user.is_admin() and venda.usuario_id != current_user.id:
        flash('Acesso não autorizado a este cupom.', 'danger')
        return redirect(url_for('vendas'))
            
    # Renderiza um novo template 'cupom.html'
    return render_template('cupom.html', venda=venda)


@app.route('/venda/comprovante_cancelamento/<int:venda_id>')
@login_required
def comprovante_cancelamento(venda_id):
    """
    Comprovante de cancelamento da venda, com o resumo do estorno do PIX.

    O cancelamento em Relatórios redireciona para cá com ``imprimir=1``,
    abrindo a impressão automaticamente. O comprovante também pode ser
    reimpresso depois pelo botão da lista de cupons.
    """
    venda = db.session.get(Venda, venda_id)
    if not venda:
        flash('Venda não encontrada.', 'danger')
        return redirect(url_for('dashboard'))

    # Apenas o admin ou o operador que fez a venda podem ver o comprovante.
    if not current_user.is_admin() and venda.usuario_id != current_user.id:
        flash('Acesso não autorizado a este comprovante.', 'danger')
        return redirect(url_for('vendas'))

    imprimir = str(request.args.get('imprimir', '')).lower() in ('1', 'true', 'sim', 'on')
    filtros = request.args.to_dict()
    filtros.pop('imprimir', None)
    return render_template(
        'comprovante_cancelamento.html',
        venda=venda,
        estorno=_estorno_venda_info(venda),
        imprimir=imprimir,
        voltar_url=url_for('relatorios', **filtros),
    )


@app.route('/venda/cupom_orcamento/<int:orcamento_id>')
@login_required
def cupom_orcamento(orcamento_id):
    """
    Exibe o cupom de orçamento para impressão.
    """
    orcamento = db.session.get(Venda, orcamento_id)
    if not orcamento:
        flash('Orçamento não encontrado.', 'danger')
        return redirect(url_for('dashboard'))
    
    if orcamento.status != 'orcamento':
        flash('Este registro não é um orçamento.', 'warning')
        return redirect(url_for('vendas'))

    # Apenas o admin ou o operador que criou o orçamento pode visualizá-lo
    if not current_user.is_admin() and orcamento.usuario_id != current_user.id:
        flash('Acesso não autorizado a este orçamento.', 'danger')
        return redirect(url_for('vendas'))
    
    return render_template('orcamento.html', orcamento=orcamento)


# =============================================================================
#           INÍCIO DA NOVA ROTA (EXPORTAR EXCEL)
# =============================================================================
@app.route('/relatorios/exportar')
@login_required
def exportar_relatorio():
    """
    Gera e baixa uma planilha Excel com os dados do relatório de vendas.
    """
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    # --- 1. REPETE A LÓGICA DE FILTRO DA ROTA 'relatorios' ---
    # (Pega os valores da query string)
    data_inicio_str = request.args.get('inicio')
    data_fim_str = request.args.get('fim')
    caixa_id_str = request.args.get('caixa_id', '0')
    try:
        caixa_selecionado = int(caixa_id_str)
    except (TypeError, ValueError):
        caixa_selecionado = 0
    forma_pgto_selecionada = request.args.get('forma_pgto', 'todos')

    # ===========================================================
    #           CORREÇÃO DE FUSO (Usar HORA LOCAL)
    # ===========================================================
    # (Define o padrão de 7 dias LOCAL se não vier na query string)
    hoje_local = date.today() # CORRIGIDO
    if not data_inicio_str:
        data_inicio_str = (hoje_local - timedelta(days=6)).strftime('%Y-%m-%d')
    if not data_fim_str:
        data_fim_str = hoje_local.strftime('%Y-%m-%d')

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
    except ValueError:
        data_fim_dt_local = datetime.now().replace(hour=23, minute=59, second=59) # CORRIGIDO
        data_inicio_dt_local = (data_fim_dt_local - timedelta(days=6)).replace(hour=0, minute=0, second=0) # CORRIGIDO
        data_inicio_str = data_inicio_dt_local.strftime('%Y-%m-%d')
        data_fim_str = data_fim_dt_local.strftime('%Y-%m-%d')
        data_inicio = data_inicio_dt_local
        data_fim = data_fim_dt_local
    # ===========================================================
    #           FIM DA CORREÇÃO DE FUSO
    # ===========================================================


    # --- 2. EXECUTA A MESMA CONSULTA DE VENDAS ---
    query_vendas = db.session.query(Venda).filter(
        Venda.status == 'finalizada',
        Venda.data_venda.between(data_inicio, data_fim)
    )
    
    if caixa_selecionado > 0:
        query_vendas = query_vendas.filter(Venda.usuario_id == caixa_selecionado)
    if forma_pgto_selecionada == 'dinheiro':
        query_vendas = query_vendas.filter(Venda.valor_dinheiro > 0)
    elif forma_pgto_selecionada == 'cartao':
        query_vendas = query_vendas.filter(Venda.valor_cartao > 0)
    elif forma_pgto_selecionada == 'pix':
        query_vendas = query_vendas.filter(Venda.valor_pix > 0)
    elif forma_pgto_selecionada == 'multiplo':
        query_vendas = query_vendas.filter(Venda.forma_pagamento == 'multiplo')

    vendas_detalhe = query_vendas.order_by(Venda.data_venda.desc()).all()

    # --- 3. PREPARA OS DADOS PARA O PANDAS ---
    dados_para_planilha = []
    for venda in vendas_detalhe:
        dados_para_planilha.append({
            'Nº Cupom': venda.numero_venda,
            'Data Venda': venda.data_venda.strftime('%Y-%m-%d %H:%M:%S'),
            'Qtd.': sum(item.quantidade for item in venda.itens),
            'Subtotal (R$)': venda.valor_total,
            'Forma Pgto': venda.forma_pagamento.title(),
            'Operador': venda.operador.nome
        })

    if not dados_para_planilha:
        flash('Nenhum dado encontrado para exportar.', 'warning')
        return redirect(url_for('relatorios', **request.args))

    # --- 4. GERA A PLANILHA EM MEMÓRIA ---
    df = pd.DataFrame(dados_para_planilha)
    
    # Cria um buffer de Bytes em memória
    output = io.BytesIO()
    
    # Escreve o DataFrame no buffer usando ExcelWriter
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Relatorio_Vendas', index=False)
    
    output.seek(0) # Volta ao início do buffer

    # --- 5. CRIA A RESPOSTA E ENVIA O ARQUIVO ---
    nome_arquivo = f"Relatorio_Vendas_{data_inicio_str}_a_{data_fim_str}.xlsx"
    
    response = make_response(output.read())
    response.headers["Content-Disposition"] = f"attachment; filename={nome_arquivo}"
    response.headers["Content-type"] = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
    
    return response

# =============================================================================
#           FIM DA NOVA ROTA (EXPORTAR EXCEL)
# =============================================================================


# =============================================================================
# ROTAS DO PDV (PONTO DE VENDA) - API
# =============================================================================

# --- ROTA DA API MODIFICADA (BUSCA POR CÓDIGO E ID) ---
@app.route('/api/produto/<string:codigo>')
@login_required
def api_buscar_produto(codigo):
    """
    API para buscar produto pelo código de barras OU pelo ID.
    Chamado pelo JavaScript do PDV.
    """
    # Verifica se o caixa está aberto
    caixa_aberto, _ = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403
    
    produto = None
    
    # 1. Tenta buscar pelo Código de Barras primeiro
    produto = Produto.query.filter_by(codigo_barras=codigo, ativo=True).first()
    
    # 2. Se não encontrou, tenta buscar pelo ID (Código do Produto)
    if not produto:
        try:
            # Tenta converter o código para um inteiro (ID)
            produto_id = int(codigo)
            produto = db.session.get(Produto, produto_id) # Usando a nova sintaxe
            # Verifica se o produto encontrado por ID está ativo
            if produto and not produto.ativo:
                produto = None # Se não estiver ativo, trata como não encontrado
        except ValueError:
            # Se o código não for um número, ignora a busca por ID
            pass

    # 3. Se não encontrou, tenta buscar pelo Nome (parcial ou exato)
    if not produto:
        produto = Produto.query.filter(
            Produto.nome.ilike(f"%{codigo}%"),
            Produto.ativo == True
        ).first()

    # 4. Verifica o resultado da busca
    if not produto:
        return jsonify({'error': 'Produto não encontrado'}), 404
        
    if produto.estoque_atual <= 0:
        return jsonify({'error': f'Produto sem estoque: {produto.nome}'}), 400
        
    # GERA A URL DA IMAGEM SE ELA EXISTIR
    imagem_path = None
    if produto.imagem_url:
        # Usa url_for para gerar o caminho correto
        imagem_path = url_for('static', filename=produto.imagem_url.replace('static/', '', 1))
        
    return jsonify({
        'id': produto.id,
        'nome': produto.nome,
        'preco_venda': produto.preco_venda,
        'estoque_atual': produto.estoque_atual,
        'imagem_url': imagem_path
    })

# =============================================================================
#           INÍCIO DA NOVA ROTA (BUSCAR POR NOME - F2)
# =============================================================================
@app.route('/api/produtos/buscar')
@login_required
def api_buscar_produtos_por_nome():
    """
    API para buscar produtos por nome ou código de barras (para o modal F2).
    """
    # Verifica se o caixa está aberto
    caixa_aberto, _ = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403
        
    termo_busca = request.args.get('nome', '')
    
    if len(termo_busca) < 2:
        return jsonify([]) # Retorna lista vazia se a busca for muito curta

    # Cria o filtro (ilike não diferencia maiúsculas/minúsculas)
    filtro_like = f"%{termo_busca}%"
    
    # Busca por nome, código de barras OU id
    filtros = [
        Produto.nome.ilike(filtro_like),
        Produto.codigo_barras.ilike(filtro_like)
    ]
    if termo_busca.isdigit():
        filtros.append(Produto.id == int(termo_busca))
        
    produtos_encontrados = Produto.query.filter(
        or_(*filtros),
        Produto.ativo == True
    ).order_by(Produto.nome).limit(20).all() # Limita a 20 resultados

    # Formata os resultados
    resultados_json = []
    for produto in produtos_encontrados:
        imagem_path = None
        if produto.imagem_url:
            imagem_path = url_for('static', filename=produto.imagem_url.replace('static/', '', 1))
            
        resultados_json.append({
            'id': produto.id,
            'nome': produto.nome,
            'codigo_barras': produto.codigo_barras,
            'preco_venda': produto.preco_venda,
            'estoque_atual': produto.estoque_atual,
            'imagem_url': imagem_path
        })
        
    return jsonify(resultados_json)
# =============================================================================
#           FIM DA NOVA ROTA
# =============================================================================

# =============================================================================
#           INÍCIO DA NOVA ROTA (LISTAR/CARREGAR ORÇAMENTOS)
# =============================================================================
def limpar_orcamentos_vencidos():
    """Cancela orçamentos mais antigos que 7 dias"""
    limite = datetime.now() - timedelta(days=7)
    vencidos = Venda.query.filter(
        Venda.status == 'orcamento',
        Venda.data_venda < limite
    ).all()
    
    for orc in vencidos:
        orc.status = 'cancelada'
    
    if vencidos:
        try:
            db.session.commit()
        except Exception:
            db.session.rollback()

@app.route('/api/orcamentos_pendentes')
@login_required
def api_orcamentos_pendentes():
    # Verifica se o caixa está aberto
    caixa_aberto, _ = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403
        
    limpar_orcamentos_vencidos()
    
    query = Venda.query.filter_by(status='orcamento')
    # Operadores enxergam apenas os próprios orçamentos; admin vê todos
    if not current_user.is_admin():
        query = query.filter(Venda.usuario_id == current_user.id)

    pendentes = query.order_by(Venda.data_venda.desc()).limit(50).all()
    
    resultados = []
    for p in pendentes:
        resultados.append({
            'id': p.id,
            'numero': p.numero_venda,
            'data': p.data_venda.strftime('%d/%m/%Y %H:%M'),
            'operador': p.operador.nome,
            'total': p.valor_total
        })
        
    return jsonify(resultados)

@app.route('/api/orcamento/<int:id>')
@login_required
def api_carregar_orcamento(id):
    caixa_aberto, _ = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403
        
    orcamento = db.session.get(Venda, id)
    if not orcamento or orcamento.status != 'orcamento':
        return jsonify({'error': 'Orçamento não encontrado ou inativo.'}), 404

    # Operadores só podem carregar os próprios orçamentos
    if not current_user.is_admin() and orcamento.usuario_id != current_user.id:
        return jsonify({'error': 'Acesso não autorizado a este orçamento.'}), 403
        
    itens_json = []
    for item in orcamento.itens:
        itens_json.append({
            'id': item.produto.id,
            'nome': item.produto.nome,
            'preco_venda': item.preco_unitario,
            'quantidade': item.quantidade,
            'subtotal': item.subtotal,
            'estoque_atual': item.produto.estoque_atual
        })
        
    return jsonify({
        'id': orcamento.id,
        'numero': orcamento.numero_venda,
        'itens': itens_json
    })
# =============================================================================
#           FIM DA NOVA ROTA (LISTAR/CARREGAR ORÇAMENTOS)
# =============================================================================

def _preparar_itens_venda(itens_json):
    """Valida os itens do carrinho e devolve [(Produto, quantidade), ...]."""
    if not isinstance(itens_json, list) or not itens_json:
        raise DadosInvalidos('Carrinho vazio.')
    if len(itens_json) > 200:
        raise DadosInvalidos('Carrinho com itens demais.')

    quantidades = {}
    for item in itens_json:
        if not isinstance(item, dict):
            raise DadosInvalidos('Item do carrinho inválido.')
        try:
            produto_id = int(item.get('id'))
            quantidade = int(item.get('quantidade'))
        except (TypeError, ValueError):
            raise DadosInvalidos('Produto ou quantidade inválidos no carrinho.')
        if quantidade <= 0:
            raise DadosInvalidos('A quantidade de cada item deve ser maior que zero.')
        if quantidade > 9999:
            raise DadosInvalidos('Quantidade acima do limite permitido.')
        quantidades[produto_id] = quantidades.get(produto_id, 0) + quantidade

    preparados = []
    for produto_id, quantidade in quantidades.items():
        if quantidade > 9999:
            raise DadosInvalidos('Quantidade acima do limite permitido.')
        produto = db.session.get(Produto, produto_id)
        if not produto or not produto.ativo:
            raise DadosInvalidos(f'Produto ID {produto_id} não encontrado ou inativo.')
        preparados.append((produto, quantidade))
    return preparados


# =============================================================================
#           PIX ONLINE - ROTAS DE CRIAÇÃO, CONSULTA E WEBHOOK
# =============================================================================

@app.route('/api/pix/criar', methods=['POST'])
@login_required
def api_pix_criar():
    """
    Cria uma cobrança PIX no Mercado Pago e devolve o QR Code.

    A venda NÃO é gravada aqui: o carrinho fica reservado em PagamentoPix e a
    venda só é criada quando o Mercado Pago confirmar o pagamento.
    """
    caixa_aberto, _movimento = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403

    if not _pix_online_ativo():
        return jsonify({
            'error': 'PIX online não está ativado. Configure o Mercado Pago em Configurações.'
        }), 400

    dados = request.get_json(silent=True) or {}
    referencia = None
    try:
        itens = _preparar_itens_venda(dados.get('itens'))

        valor_total = 0.0
        itens_salvar = []
        for produto, quantidade in itens:
            if produto.estoque_atual < quantidade:
                raise DadosInvalidos(f'Estoque insuficiente para {produto.nome}.')
            preco = _money(produto.preco_venda)
            valor_total = _money(valor_total + _money(preco * quantidade))
            itens_salvar.append({'id': produto.id, 'quantidade': quantidade})

        if valor_total <= 0:
            raise DadosInvalidos('O total da venda deve ser maior que zero.')

        # Rateio: PIX integral ou múltiplo (parte em dinheiro/cartão + parte PIX).
        rateio = _pagamento_pix_normalizado(dados, valor_total)
        valor_cobranca = _money(rateio['valor_pix'])

        # Orçamento de origem só é aceito se existir e pertencer ao operador.
        orcamento_id = _id_orcamento_origem(dados.get('orcamento_origem_id'))
        if orcamento_id:
            orcamento = db.session.get(Venda, orcamento_id)
            if (not orcamento or orcamento.status != 'orcamento'
                    or (not current_user.is_admin()
                        and orcamento.usuario_id != current_user.id)):
                orcamento_id = None

        expiracao_iso, minutos = _mp_expiracao_pix()
        referencia = f'PIX{int(datetime.now().timestamp())}{secrets.token_hex(3).upper()}'

        pagamento = PagamentoPix(
            referencia=referencia,
            usuario_id=current_user.id,
            valor_total=valor_total,
            itens_json=json.dumps(itens_salvar),
            pagamento_json=json.dumps(rateio),
            orcamento_origem_id=orcamento_id,
            status_mp='criando',
            expira_em=datetime.now() + timedelta(minutes=minutos)
        )
        db.session.add(pagamento)
        db.session.commit()

        corpo = {
            'type': 'online',
            'total_amount': f'{valor_cobranca:.2f}',
            'external_reference': referencia,
            'processing_mode': 'automatic',
            'transactions': {
                'payments': [{
                    'amount': f'{valor_cobranca:.2f}',
                    'payment_method': {'id': 'pix', 'type': 'bank_transfer'},
                    'expiration_time': expiracao_iso,
                }]
            },
            'payer': {'email': _mp_payer_email()},
        }

        order = _mp_requisicao(
            'POST', '/v1/orders', corpo, chave_idempotencia=referencia
        )
        info = _mp_extrair_pagamento(order)
        _pix_atualizar_registro(pagamento, info)
        # Persiste os dados do Mercado Pago antes de finalizar, para que uma
        # eventual falha de estoque não perca a referência da cobrança.
        db.session.commit()

        if info.get('status') in PIX_STATUS_APROVADO:
            venda = _pix_finalizar_venda(pagamento)
            return jsonify(_pix_resposta(pagamento, venda))

        return jsonify(_pix_resposta(pagamento))

    except DadosInvalidos as erro:
        db.session.rollback()
        if referencia:
            registro = PagamentoPix.query.filter_by(referencia=referencia).first()
            if registro and registro.order_id and not registro.venda_id:
                registro.status_mp = 'pago_sem_estoque'
                registro.status_detalhe = 'stock_error'
                registro.erro = str(erro)[:255]
                db.session.commit()
        return jsonify({'error': str(erro)}), 400
    except FalhaPix as erro:
        db.session.rollback()
        if referencia:
            registro = PagamentoPix.query.filter_by(referencia=referencia).first()
            if registro and not registro.venda_id:
                registro.status_mp = 'erro'
                registro.status_detalhe = 'create_error'
                registro.erro = str(erro)[:255]
                db.session.commit()
        return jsonify({'error': str(erro)}), 502
    except Exception as erro:
        db.session.rollback()
        app.logger.exception('Erro ao criar cobrança PIX: %s', erro)
        return jsonify({'error': 'Erro ao gerar a cobrança PIX.'}), 500


@app.route('/api/pix/<referencia>/status')
@login_required
def api_pix_status(referencia):
    """Consulta o status da cobrança e finaliza a venda quando aprovada."""
    pagamento = PagamentoPix.query.filter_by(referencia=referencia).first()
    if not pagamento or (not current_user.is_admin()
                         and pagamento.usuario_id != current_user.id):
        return jsonify({'error': 'Cobrança PIX não encontrada.'}), 404

    if pagamento.venda_id:
        venda = db.session.get(Venda, pagamento.venda_id)
        return jsonify(_pix_resposta(pagamento, venda))

    if pagamento.status_mp == 'pago_sem_estoque':
        return jsonify({
            'referencia': pagamento.referencia,
            'status': 'pago_sem_estoque',
            'pago': False,
            'erro': pagamento.erro or 'PIX pago, mas a venda não pôde ser registrada.'
        }), 409

    if pagamento.status_mp in PIX_STATUS_ENCERRADO:
        return jsonify(_pix_resposta(pagamento))

    if not pagamento.order_id:
        if pagamento.status_mp == 'erro':
            return jsonify({'error': pagamento.erro or 'Falha ao gerar a cobrança PIX.'}), 409
        return jsonify(_pix_resposta(pagamento))

    try:
        order = _mp_requisicao('GET', f'/v1/orders/{pagamento.order_id}')
        info = _mp_extrair_pagamento(order)
        _pix_atualizar_registro(pagamento, info)

        if (info.get('status') in PIX_STATUS_APROVADO
                or info.get('payment_status') in PIX_STATUS_APROVADO):
            venda = _pix_finalizar_venda(pagamento)
            return jsonify(_pix_resposta(pagamento, venda))

        db.session.commit()
        return jsonify(_pix_resposta(pagamento))

    except DadosInvalidos as erro:
        db.session.rollback()
        app.logger.error('PIX %s aprovado sem venda: %s', referencia, erro)
        registro = PagamentoPix.query.filter_by(referencia=referencia).first()
        if registro and not registro.venda_id:
            registro.status_mp = 'pago_sem_estoque'
            registro.status_detalhe = 'stock_error'
            registro.erro = str(erro)[:255]
            db.session.commit()
        return jsonify({
            'referencia': referencia,
            'status': 'pago_sem_estoque',
            'pago': False,
            'erro': str(erro)
        }), 409
    except FalhaPix as erro:
        db.session.rollback()
        return jsonify({
            'error': str(erro),
            'referencia': referencia,
            'status': 'indisponivel'
        }), 502


@app.route('/api/pix/<referencia>/cancelar', methods=['POST'])
@login_required
def api_pix_cancelar(referencia):
    """Cancela uma cobrança PIX que ainda não foi paga."""
    pagamento = PagamentoPix.query.filter_by(referencia=referencia).first()
    if not pagamento or (not current_user.is_admin()
                         and pagamento.usuario_id != current_user.id):
        return jsonify({'error': 'Cobrança PIX não encontrada.'}), 404

    if pagamento.venda_id:
        return jsonify({'error': 'Este PIX já foi pago e a venda já foi registrada.'}), 409

    if pagamento.status_mp in ('processed', 'pago_sem_estoque'):
        return jsonify({
            'error': 'Este PIX já foi pago. Para devolver o valor, faça um estorno no Mercado Pago.'
        }), 409

    if pagamento.order_id and pagamento.status_mp not in PIX_STATUS_ENCERRADO:
        try:
            order = _mp_requisicao(
                'POST',
                f'/v1/orders/{pagamento.order_id}/cancel',
                corpo={},
                chave_idempotencia=f'{pagamento.referencia}-cancel'
            )
            info = _mp_extrair_pagamento(order)
            _pix_atualizar_registro(pagamento, info)
            if (info.get('status') in PIX_STATUS_APROVADO
                    or info.get('payment_status') in PIX_STATUS_APROVADO):
                venda = _pix_finalizar_venda(pagamento)
                return jsonify({
                    'error': 'O pagamento foi aprovado antes do cancelamento; a venda foi registrada.',
                    'venda_id': venda.id
                }), 409
        except DadosInvalidos as erro:
            db.session.rollback()
            registro = PagamentoPix.query.filter_by(referencia=referencia).first()
            if registro and registro.order_id and not registro.venda_id:
                registro.status_mp = 'pago_sem_estoque'
                registro.status_detalhe = 'stock_error'
                registro.erro = str(erro)[:255]
                db.session.commit()
            return jsonify({'error': str(erro)}), 409
        except FalhaPix as erro:
            db.session.rollback()
            # A cobrança pode já ter expirado/encerrado no Mercado Pago; nesse
            # caso o cancelamento remoto falha, mas não há mais nada a pagar.
            # Confere o status atual e, se estiver encerrado, libera o PDV.
            registro = PagamentoPix.query.filter_by(referencia=referencia).first()
            info = None
            if registro and registro.order_id and not registro.venda_id:
                try:
                    consulta = _mp_requisicao('GET', f'/v1/orders/{registro.order_id}')
                    info = _mp_extrair_pagamento(consulta)
                except FalhaPix:
                    app.logger.warning(
                        'PIX %s: não foi possível confirmar o status antes de cancelar.',
                        referencia
                    )

            if info:
                _pix_atualizar_registro(registro, info)
                aprovado = (info.get('status') in PIX_STATUS_APROVADO
                            or info.get('payment_status') in PIX_STATUS_APROVADO)
                if aprovado:
                    try:
                        venda = _pix_finalizar_venda(registro)
                    except DadosInvalidos as erro_venda:
                        db.session.rollback()
                        return jsonify({'error': str(erro_venda)}), 409
                    return jsonify({
                        'error': 'O pagamento foi aprovado antes do cancelamento; a venda foi registrada.',
                        'venda_id': venda.id
                    }), 409

                encerrado = (info.get('status') in PIX_STATUS_ENCERRADO
                             or info.get('payment_status') in PIX_STATUS_ENCERRADO)
                if encerrado:
                    _pix_encerrar_local(registro)
                    return jsonify({'success': True, 'status': 'canceled'})

            return jsonify({'error': str(erro)}), 502

    _pix_encerrar_local(pagamento)
    return jsonify({'success': True, 'status': 'canceled'})


@app.route('/webhooks/mercadopago', methods=['POST'])
def webhook_mercadopago():
    """
    Recebe notificações do Mercado Pago (evento "Order").

    O polling do PDV já confirma o pagamento; o webhook é um caminho extra
    para quando o servidor tiver uma URL pública/HTTPS configurada.
    """
    if not _validar_assinatura_webhook():
        return jsonify({'error': 'Assinatura inválida.'}), 401

    corpo = request.get_json(silent=True) or {}
    tipo = corpo.get('type') or request.args.get('type')
    if tipo != 'order':
        return jsonify({'ok': True})

    order_id = ((corpo.get('data') or {}).get('id')
                or request.args.get('data.id')
                or request.args.get('data_id'))
    if not order_id:
        return jsonify({'ok': True})

    pagamento = PagamentoPix.query.filter_by(order_id=str(order_id)).first()
    if not pagamento:
        return jsonify({'ok': True})
    if pagamento.venda_id or pagamento.status_mp in PIX_STATUS_ENCERRADO:
        return jsonify({'ok': True})

    try:
        order = _mp_requisicao('GET', f'/v1/orders/{order_id}')
        info = _mp_extrair_pagamento(order)
        _pix_atualizar_registro(pagamento, info)

        if (info.get('status') in PIX_STATUS_APROVADO
                or info.get('payment_status') in PIX_STATUS_APROVADO):
            _pix_finalizar_venda(pagamento)
        else:
            db.session.commit()
    except DadosInvalidos as erro:
        db.session.rollback()
        app.logger.error('Webhook PIX %s aprovado sem venda: %s', order_id, erro)
        registro = PagamentoPix.query.filter_by(order_id=str(order_id)).first()
        if registro and not registro.venda_id:
            registro.status_mp = 'pago_sem_estoque'
            registro.status_detalhe = 'stock_error'
            registro.erro = str(erro)[:255]
            db.session.commit()
    except FalhaPix as erro:
        db.session.rollback()
        app.logger.warning('Webhook PIX %s falhou: %s', order_id, erro)
        return jsonify({'error': str(erro)}), 500

    return jsonify({'ok': True})


@app.route('/vendas/finalizar', methods=['POST'])
@login_required
def finalizar_venda():
    """
    API para finalizar a venda.
    Recebe os dados do carrinho via JSON do JavaScript.
    """
    # Verifica se o caixa está aberto
    caixa_aberto, movimento_atual = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403

    data = request.get_json(silent=True)
    if not data:
        return jsonify({'error': 'Dados da venda inválidos.'}), 400

    try:
        itens = _preparar_itens_venda(data.get('itens'))

        forma_pagamento = data.get('forma_pagamento')
        if forma_pagamento not in ('dinheiro', 'cartao', 'pix', 'multiplo'):
            raise DadosInvalidos('Forma de pagamento inválida.')

        # O total é calculado no servidor, com os preços atuais do banco.
        # Os preços enviados pelo navegador são ignorados.
        valor_total_venda = 0.0
        itens_venda_db = []
        for produto, quantidade in itens:
            preco_unitario = _money(produto.preco_venda)
            subtotal = _money(preco_unitario * quantidade)
            valor_total_venda = _money(valor_total_venda + subtotal)
            itens_venda_db.append(ItemVenda(
                produto_id=produto.id,
                quantidade=quantidade,
                preco_unitario=preco_unitario,
                subtotal=subtotal
            ))

        if valor_total_venda <= 0:
            raise DadosInvalidos('O total da venda deve ser maior que zero.')

        # --- Validação dos valores de pagamento ---
        valor_dinheiro = _money(data.get('valor_dinheiro', 0) or 0)
        valor_cartao = _money(data.get('valor_cartao', 0) or 0)
        valor_pix = _money(data.get('valor_pix', 0) or 0)
        valor_pago_informado = _money(data.get('valor_pago', 0) or 0)

        if forma_pagamento == 'dinheiro':
            valor_dinheiro = valor_pago_informado
            valor_cartao = 0.0
            valor_pix = 0.0
            if valor_dinheiro < valor_total_venda:
                raise DadosInvalidos('Valor pago em dinheiro é insuficiente.')
            troco = _money(valor_dinheiro - valor_total_venda)
            valor_pago = valor_dinheiro

        elif forma_pagamento == 'multiplo':
            if valor_dinheiro < 0 or valor_cartao < 0 or valor_pix < 0:
                raise DadosInvalidos('Os valores de pagamento não podem ser negativos.')

            valor_pago = _money(valor_dinheiro + valor_cartao + valor_pix)
            if abs(valor_pago - valor_pago_informado) > 0.01:
                raise DadosInvalidos('A soma dos pagamentos não confere com o valor informado.')
            if valor_pago < valor_total_venda:
                raise DadosInvalidos('A soma dos múltiplos valores é insuficiente.')

            troco = _money(valor_pago - valor_total_venda)
            if troco > valor_dinheiro:
                raise DadosInvalidos('O troco não pode ser maior que o valor pago em dinheiro.')

        else:
            # Cartão e PIX são cobrados exatamente pelo total
            valor_dinheiro = 0.0
            valor_cartao = valor_total_venda if forma_pagamento == 'cartao' else 0.0
            valor_pix = valor_total_venda if forma_pagamento == 'pix' else 0.0
            valor_pago = valor_total_venda
            troco = 0.0

        nova_venda = Venda(
            numero_venda=_gerar_numero_venda('V'),
            valor_total=valor_total_venda,
            valor_pago=_money(valor_pago),
            troco=_money(troco),
            valor_dinheiro=_money(valor_dinheiro),
            valor_cartao=_money(valor_cartao),
            valor_pix=_money(valor_pix),
            forma_pagamento=forma_pagamento,
            status='finalizada',
            usuario_id=current_user.id
        )
        nova_venda.itens = itens_venda_db

        # --- Baixa atômica de estoque ---
        # O WHERE com estoque_atual >= quantidade impede que dois PDVs
        # vendam a mesma última unidade ao mesmo tempo.
        for produto, quantidade in itens:
            resultado = db.session.execute(
                update(Produto)
                .where(
                    Produto.id == produto.id,
                    Produto.ativo.is_(True),
                    Produto.estoque_atual >= quantidade
                )
                .values(estoque_atual=Produto.estoque_atual - quantidade)
            )
            if resultado.rowcount != 1:
                raise DadosInvalidos(f'Estoque insuficiente para {produto.nome}.')

        # Converte orçamento de origem (se houver e pertencer ao operador)
        orcamento_origem_id = data.get('orcamento_origem_id')
        if orcamento_origem_id:
            try:
                orc_origem = db.session.get(Venda, int(orcamento_origem_id))
            except (TypeError, ValueError):
                orc_origem = None
            if (orc_origem and orc_origem.status == 'orcamento'
                    and (current_user.is_admin() or orc_origem.usuario_id == current_user.id)):
                orc_origem.status = 'aprovado'

        db.session.add(nova_venda)
        db.session.flush()

        # Registra a saída no estoque na MESMA transação da venda
        for item in itens_venda_db:
            db.session.add(MovimentoEstoque(
                produto_id=item.produto_id,
                quantidade=item.quantidade,
                tipo_movimento='saida',
                usuario_id=current_user.id,
                referencia_id=nova_venda.id,
                observacao=f'Venda {nova_venda.numero_venda}'
            ))

        db.session.commit()

        return jsonify({
            'success': 'Venda finalizada com sucesso!',
            'venda_id': nova_venda.id,
            'numero_venda': nova_venda.numero_venda
        })

    except DadosInvalidos as erro:
        db.session.rollback()
        return jsonify({'error': str(erro)}), 400
    except Exception as erro:
        db.session.rollback()
        app.logger.exception('Erro ao finalizar venda: %s', erro)
        return jsonify({'error': 'Erro ao finalizar a venda. Tente novamente.'}), 500

# =============================================================================
#           INÍCIO DA NOVA ROTA (ORÇAMENTO)
# =============================================================================
@app.route('/vendas/orcamento', methods=['POST'])
@login_required
def gerar_orcamento():
    """
    API para gerar um orçamento.
    Recebe os dados do carrinho via JSON do JavaScript.
    Não deduz estoque e não exige pagamento.
    """
    # Verifica se o caixa está aberto (opcional para orçamento, mas vamos manter a consistência)
    caixa_aberto, movimento_atual = get_caixa_aberto()
    if not caixa_aberto:
        return jsonify({'error': 'Caixa está fechado!'}), 403

    data = request.get_json(silent=True)
    if not data:
        return jsonify({'error': 'Dados do orçamento inválidos.'}), 400

    try:
        itens = _preparar_itens_venda(data.get('itens'))

        valor_total_orcamento = 0.0
        itens_orcamento_db = []
        for produto, quantidade in itens:
            preco_unitario = _money(produto.preco_venda)
            subtotal = _money(preco_unitario * quantidade)
            valor_total_orcamento = _money(valor_total_orcamento + subtotal)
            itens_orcamento_db.append(ItemVenda(
                produto_id=produto.id,
                quantidade=quantidade,
                preco_unitario=preco_unitario,
                subtotal=subtotal
            ))

        if valor_total_orcamento <= 0:
            raise DadosInvalidos('O total do orçamento deve ser maior que zero.')

        novo_orcamento = Venda(
            numero_venda=_gerar_numero_venda('ORC-'),
            valor_total=valor_total_orcamento,
            valor_pago=0,
            valor_dinheiro=0,
            valor_cartao=0,
            valor_pix=0,
            troco=0,
            forma_pagamento='orcamento',
            status='orcamento',
            usuario_id=current_user.id
        )
        novo_orcamento.itens = itens_orcamento_db

        db.session.add(novo_orcamento)
        db.session.commit()

        return jsonify({
            'success': 'Orçamento gerado com sucesso!',
            'orcamento_id': novo_orcamento.id,
            'numero_orcamento': novo_orcamento.numero_venda
        })

    except DadosInvalidos as erro:
        db.session.rollback()
        return jsonify({'error': str(erro)}), 400
    except Exception as erro:
        db.session.rollback()
        app.logger.exception('Erro ao gerar orçamento: %s', erro)
        return jsonify({'error': 'Erro ao gerar o orçamento. Tente novamente.'}), 500

# =============================================================================
#           FIM DA NOVA ROTA (ORÇAMENTO)
# =============================================================================

# =============================================================================
#           INÍCIO DA NOVA ROTA (CUPOM FECHAMENTO)
# =============================================================================

@app.route('/caixa/cupom_fechamento')
@app.route('/caixa/cupom_fechamento/<int:movimento_id>')
@login_required
def cupom_fechamento(movimento_id=None):
    """
    Gera um cupom/relatório de fechamento para o caixa ativo ou histórico.
    """
    if movimento_id is not None:
        movimento_atual = db.session.get(MovimentoCaixa, movimento_id)
        if not movimento_atual:
            flash('Movimento de caixa não encontrado.', 'danger')
            return redirect(url_for('dashboard'))
        # Verifica permissão: apenas Admin ou o próprio operador do caixa
        if not current_user.is_admin() and movimento_atual.usuario_id != current_user.id:
            flash('Acesso não autorizado!', 'danger')
            return redirect(url_for('vendas'))
    else:
        caixa_aberto, movimento_atual = get_caixa_aberto()
        if not caixa_aberto:
            flash('Não há caixa aberto para gerar relatório.', 'warning')
            if current_user.is_admin():
                return redirect(url_for('dashboard'))
            return redirect(url_for('vendas'))

    # Para buscar as vendas do período
    data_limite = movimento_atual.data_fechamento if movimento_atual.status == 'fechado' else datetime.now()
    
    query_vendas = Venda.query.filter(
        Venda.data_venda >= movimento_atual.data_abertura,
        Venda.data_venda <= data_limite,
        Venda.usuario_id == movimento_atual.usuario_id,
        Venda.status == 'finalizada'
    )
    
    vendas_periodo = query_vendas.all()
    total_vendas_count = len(vendas_periodo)

    vendas_agrupadas = db.session.query(
        func.sum(Venda.valor_dinheiro - Venda.troco).label('dinheiro'),
        func.sum(Venda.valor_cartao).label('cartao'),
        func.sum(Venda.valor_pix).label('pix')
    ).filter(
        Venda.data_venda >= movimento_atual.data_abertura,
        Venda.data_venda <= data_limite,
        Venda.usuario_id == movimento_atual.usuario_id,
        Venda.status == 'finalizada'
    ).first()

    totais = {
        'dinheiro': float(vendas_agrupadas.dinheiro or 0.0),
        'cartao': float(vendas_agrupadas.cartao or 0.0),
        'pix': float(vendas_agrupadas.pix or 0.0),
        'total_geral': 0.0,
        'total_vendas_count': total_vendas_count
    }
    totais['total_geral'] = totais['dinheiro'] + totais['cartao'] + totais['pix']
    
    saldo_esperado_dinheiro = movimento_atual.saldo_inicial + totais['dinheiro']

    return render_template('cupom_fechamento.html', 
                         caixa=movimento_atual,
                         totais=totais,
                         saldo_esperado_dinheiro=saldo_esperado_dinheiro)

# =============================================================================
#           FIM DA NOVA ROTA (CUPOM FECHAMENTO)
# =============================================================================

# =============================================================================
# RELATÓRIO DE FECHAMENTO DE CAIXA (NOVO)
# =============================================================================
@app.route('/relatorios/fechamento_caixa')
@login_required
def relatorio_fechamento_caixa():
    """Rota para relatórios de fechamento de caixa dos operadores (Apenas Admin)"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    data_inicio_str = request.args.get('inicio')
    data_fim_str = request.args.get('fim')
    
    caixa_id_str = request.args.get('caixa_id', '0')
    caixa_selecionado = 0
    try:
        caixa_selecionado = int(caixa_id_str)
    except (TypeError, ValueError):
        caixa_selecionado = 0

    status_selecionado = request.args.get('status', 'todos')

    hoje_local = date.today()
    if not data_inicio_str:
        data_inicio_str = (hoje_local - timedelta(days=6)).strftime('%Y-%m-%d')
    if not data_fim_str:
        data_fim_str = hoje_local.strftime('%Y-%m-%d')

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
    except ValueError:
        flash('Formato de data inválido.', 'danger')
        data_fim = datetime.now().replace(hour=23, minute=59, second=59)
        data_inicio = (data_fim - timedelta(days=6)).replace(hour=0, minute=0, second=0)
        data_inicio_str = data_inicio.strftime('%Y-%m-%d')
        data_fim_str = data_fim.strftime('%Y-%m-%d')

    operadores = Usuario.query.filter(
        Usuario.perfil.in_(['caixa', 'admin']),
        Usuario.ativo == True
    ).order_by(Usuario.nome).all()

    query = MovimentoCaixa.query.filter(
        MovimentoCaixa.data_abertura.between(data_inicio, data_fim)
    )

    if caixa_selecionado > 0:
        query = query.filter(MovimentoCaixa.usuario_id == caixa_selecionado)

    if status_selecionado != 'todos':
        query = query.filter(MovimentoCaixa.status == status_selecionado)

    movimentos = query.order_by(MovimentoCaixa.data_abertura.desc()).all()

    movimentos_processados = []
    totais_gerais = {
        'total_inicial': 0.0,
        'total_vendas_dinheiro': 0.0,
        'total_vendas_cartao': 0.0,
        'total_vendas_pix': 0.0,
        'total_vendido': 0.0,
        'total_esperado': 0.0,
        'total_informado': 0.0,
        'total_diferenca': 0.0,
        'qtd_caixas_fechados': 0
    }

    for mov in movimentos:
        data_limite = mov.data_fechamento if mov.data_fechamento else datetime.now()
        
        vendas_resumo = db.session.query(
            func.sum(Venda.valor_dinheiro - Venda.troco).label('dinheiro'),
            func.sum(Venda.valor_cartao).label('cartao'),
            func.sum(Venda.valor_pix).label('pix'),
            func.count(Venda.id).label('qtd_vendas')
        ).filter(
            Venda.data_venda >= mov.data_abertura,
            Venda.data_venda <= data_limite,
            Venda.usuario_id == mov.usuario_id,
            Venda.status == 'finalizada'
        ).first()
        
        dinheiro = float(vendas_resumo.dinheiro or 0.0)
        cartao = float(vendas_resumo.cartao or 0.0)
        pix = float(vendas_resumo.pix or 0.0)
        total_vendas = dinheiro + cartao + pix
        qtd_vendas = int(vendas_resumo.qtd_vendas or 0)
        
        saldo_esperado = mov.saldo_inicial + dinheiro
        diferenca = 0.0
        if mov.status == 'fechado':
            diferenca = (mov.saldo_final or 0.0) - saldo_esperado
            totais_gerais['total_informado'] += (mov.saldo_final or 0.0)
            totais_gerais['total_diferenca'] += diferenca
            totais_gerais['qtd_caixas_fechados'] += 1
            
        totais_gerais['total_inicial'] += mov.saldo_inicial
        totais_gerais['total_vendas_dinheiro'] += dinheiro
        totais_gerais['total_vendas_cartao'] += cartao
        totais_gerais['total_vendas_pix'] += pix
        totais_gerais['total_vendido'] += total_vendas
        totais_gerais['total_esperado'] += saldo_esperado

        movimentos_processados.append({
            'id': mov.id,
            'operador': mov.usuario.nome,
            'status': mov.status,
            'data_abertura': mov.data_abertura,
            'data_fechamento': mov.data_fechamento,
            'saldo_inicial': mov.saldo_inicial,
            'saldo_final': mov.saldo_final,
            'vendas_dinheiro': dinheiro,
            'vendas_cartao': cartao,
            'vendas_pix': pix,
            'total_vendas': total_vendas,
            'qtd_vendas': qtd_vendas,
            'saldo_esperado': saldo_esperado,
            'diferenca': diferenca
        })

    return render_template(
        'relatorio_fechamento_caixa.html',
        movimentos=movimentos_processados,
        operadores=operadores,
        data_inicio=data_inicio_str,
        data_fim=data_fim_str,
        caixa_selecionado=caixa_selecionado,
        status_selecionado=status_selecionado,
        totais_gerais=totais_gerais
    )

@app.route('/relatorios/fechamento_caixa/exportar')
@login_required
def exportar_relatorio_fechamento_caixa():
    """Gera e baixa uma planilha Excel com os dados do relatório de fechamento de caixas"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    data_inicio_str = request.args.get('inicio')
    data_fim_str = request.args.get('fim')
    caixa_id_str = request.args.get('caixa_id', '0')
    try:
        caixa_selecionado = int(caixa_id_str)
    except (TypeError, ValueError):
        caixa_selecionado = 0
    status_selecionado = request.args.get('status', 'todos')

    hoje_local = date.today()
    if not data_inicio_str:
        data_inicio_str = (hoje_local - timedelta(days=6)).strftime('%Y-%m-%d')
    if not data_fim_str:
        data_fim_str = hoje_local.strftime('%Y-%m-%d')

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
    except ValueError:
        data_fim = datetime.now().replace(hour=23, minute=59, second=59)
        data_inicio = (data_fim - timedelta(days=6)).replace(hour=0, minute=0, second=0)

    query = MovimentoCaixa.query.filter(
        MovimentoCaixa.data_abertura.between(data_inicio, data_fim)
    )

    if caixa_selecionado > 0:
        query = query.filter(MovimentoCaixa.usuario_id == caixa_selecionado)

    if status_selecionado != 'todos':
        query = query.filter(MovimentoCaixa.status == status_selecionado)

    movimentos = query.order_by(MovimentoCaixa.data_abertura.desc()).all()

    rows = []
    for mov in movimentos:
        data_limite = mov.data_fechamento if mov.data_fechamento else datetime.now()
        
        vendas_resumo = db.session.query(
            func.sum(Venda.valor_dinheiro - Venda.troco).label('dinheiro'),
            func.sum(Venda.valor_cartao).label('cartao'),
            func.sum(Venda.valor_pix).label('pix'),
            func.count(Venda.id).label('qtd_vendas')
        ).filter(
            Venda.data_venda >= mov.data_abertura,
            Venda.data_venda <= data_limite,
            Venda.usuario_id == mov.usuario_id,
            Venda.status == 'finalizada'
        ).first()
        
        dinheiro = float(vendas_resumo.dinheiro or 0.0)
        cartao = float(vendas_resumo.cartao or 0.0)
        pix = float(vendas_resumo.pix or 0.0)
        total_vendas = dinheiro + cartao + pix
        qtd_vendas = int(vendas_resumo.qtd_vendas or 0)
        
        saldo_esperado = mov.saldo_inicial + dinheiro
        diferenca = 0.0
        if mov.status == 'fechado':
            diferenca = (mov.saldo_final or 0.0) - saldo_esperado
            
        rows.append({
            'Operador': mov.usuario.nome,
            'Status': 'Aberto' if mov.status == 'aberto' else 'Fechado',
            'Data Abertura': mov.data_abertura.strftime('%d/%m/%Y %H:%M:%S'),
            'Data Fechamento': mov.data_fechamento.strftime('%d/%m/%Y %H:%M:%S') if mov.data_fechamento else '-',
            'Saldo Inicial (R$)': mov.saldo_inicial,
            'Vendas Dinheiro (R$)': dinheiro,
            'Vendas Cartão (R$)': cartao,
            'Vendas PIX (R$)': pix,
            'Total Vendido (R$)': total_vendas,
            'Nº Vendas': qtd_vendas,
            'Saldo Esperado Dinheiro (R$)': saldo_esperado,
            'Saldo Final Contado (R$)': mov.saldo_final if mov.status == 'fechado' else '-',
            'Diferença (R$)': diferenca if mov.status == 'fechado' else '-'
        })

    df = pd.DataFrame(rows)

    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, sheet_name='Fechamentos', index=False)
        worksheet = writer.sheets['Fechamentos']
        
        # Estilização do cabeçalho com openpyxl
        from openpyxl.styles import Font, PatternFill, Alignment
        header_font = Font(name='Arial', size=11, bold=True, color='FFFFFF')
        header_fill = PatternFill(start_color='1E293B', end_color='1E293B', fill_type='solid')
        header_alignment = Alignment(horizontal='center', vertical='center', wrap_text=True)
        
        for cell in worksheet[1]:
            cell.font = header_font
            cell.fill = header_fill
            cell.alignment = header_alignment
            
        # Ajusta a largura das colunas
        for col in worksheet.columns:
            max_len = max(len(str(cell.value or '')) for cell in col)
            col_letter = col[0].column_letter
            worksheet.column_dimensions[col_letter].width = max(max_len + 3, 10)

    output.seek(0)
    
    response = make_response(output.read())
    response.headers['Content-Type'] = 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet'
    response.headers['Content-Disposition'] = f'attachment; filename=relatorio_fechamento_caixas_{data_inicio_str}_a_{data_fim_str}.xlsx'
    
    return response

# =============================================================================
#           FIM DA NOVA ROTA (CUPOM FECHAMENTO)
# =============================================================================

# =============================================================================
# INICIALIZAÇÃO DO BANCO DE DADOS
# =============================================================================

def _caminho_banco_sqlite():
    """Retorna o caminho absoluto do banco SQLite em uso (ou None)."""
    try:
        url = db.engine.url
    except Exception:
        return None
    if url.get_backend_name() != 'sqlite' or not url.database:
        return None
    if url.database == ':memory:':
        return None
    return os.path.abspath(url.database)


def fazer_backup_sqlite(manter_dias=30):
    """Cria backup consistente do banco (inclui WAL) usando a API do SQLite."""
    import sqlite3

    origem = _caminho_banco_sqlite()
    if not origem or not os.path.exists(origem):
        return None

    pasta = os.path.join(os.path.dirname(origem), 'backups')
    os.makedirs(pasta, exist_ok=True)
    nome_base = os.path.splitext(os.path.basename(origem))[0]
    destino = os.path.join(pasta, f"{nome_base}_{datetime.now():%Y-%m-%d}.db")
    if os.path.exists(destino):
        return destino

    try:
        conexao_origem = sqlite3.connect(origem, timeout=30)
        conexao_destino = sqlite3.connect(destino)
        try:
            conexao_origem.backup(conexao_destino)
        finally:
            conexao_destino.close()
            conexao_origem.close()
        app.logger.info('Backup criado em %s', destino)
    except Exception as erro:
        app.logger.exception('Falha ao gerar backup: %s', erro)
        return None

    # Remove backups mais antigos que o período de retenção
    limite = datetime.now() - timedelta(days=manter_dias)
    for nome in os.listdir(pasta):
        if not nome.endswith('.db'):
            continue
        caminho = os.path.join(pasta, nome)
        try:
            if datetime.fromtimestamp(os.path.getmtime(caminho)) < limite:
                os.remove(caminho)
        except OSError:
            pass

    return destino


def _garantir_coluna(tabela, coluna, tipo):
    """Adiciona uma coluna em tabela existente (ALTER TABLE idempotente)."""
    try:
        inspetor = inspect(db.engine)
        if tabela not in inspetor.get_table_names():
            return
        colunas = {coluna_info['name'] for coluna_info in inspetor.get_columns(tabela)}
    except Exception as erro:
        app.logger.warning('Não foi possível inspecionar %s: %s', tabela, erro)
        return

    if coluna in colunas:
        return

    try:
        with db.engine.begin() as conexao:
            conexao.execute(text(f'ALTER TABLE {tabela} ADD COLUMN {coluna} {tipo}'))
        app.logger.info('Coluna %s adicionada em %s.', coluna, tabela)
    except Exception as erro:
        app.logger.error('Falha ao adicionar coluna %s em %s: %s', coluna, tabela, erro)


def _migrar_colunas_pix():
    """
    Atualiza o esquema de bancos criados por versões anteriores.

    ``db.create_all()`` não altera tabelas existentes, então usamos
    ALTER TABLE simples e idempotente para o SQLite.
    """
    _garantir_coluna('pagamentos_pix', 'pagamento_json', 'TEXT')
    _garantir_coluna('vendas', 'data_cancelamento', 'DATETIME')


def init_db():
    """Inicializa/cria o banco de dados e os dados iniciais."""
    with app.app_context():
        # Cria todas as tabelas
        db.create_all()

        # Atualiza esquema de bancos antigos (colunas novas)
        _migrar_colunas_pix()

        # Backup diário automático (uma vez por dia)
        fazer_backup_sqlite()
        
        # Verifica se já existem usuários
        if not Usuario.query.first():
            # Credenciais iniciais: use variáveis de ambiente ou anote as
            # senhas aleatórias exibidas no log.
            admin_email = os.environ.get('CAIXA_NSG_ADMIN_EMAIL', 'admin@loja.com').strip().lower()
            admin_senha = os.environ.get('CAIXA_NSG_ADMIN_SENHA') or secrets.token_urlsafe(9)
            caixa_email = os.environ.get('CAIXA_NSG_CAIXA_EMAIL', 'caixa@loja.com').strip().lower()
            caixa_senha = os.environ.get('CAIXA_NSG_CAIXA_SENHA') or secrets.token_urlsafe(9)

            # Cria usuário administrador
            admin = Usuario(
                nome='Administrador',
                email=admin_email,
                perfil='admin'
                # O model usará datetime.now() para data_criacao
            )
            admin.set_senha(admin_senha)
            
            # Cria usuário caixa
            caixa = Usuario(
                nome='Operador Caixa',
                email=caixa_email,
                perfil='caixa'
                # O model usará datetime.now() para data_criacao
            )
            caixa.set_senha(caixa_senha)
            
            db.session.add(admin)
            db.session.add(caixa)
            
            # Adiciona alguns produtos de exemplo
            produtos_exemplo = [
                Produto(
                    codigo_barras='7891000315507',
                    nome='Arroz Integral 1kg',
                    descricao='Arroz integral tipo 1',
                    preco_venda=6.50,
                    preco_custo=4.20,
                    categoria='Alimentos',
                    estoque_atual=50,
                    estoque_minimo=10
                    # O model usará datetime.now() para data_criacao
                ),
                Produto(
                    codigo_barras='7891000053508',
                    nome='Feijão Carioca 1kg',
                    descricao='Feijão carioca tipo 1',
                    preco_venda=8.90,
                    preco_custo=5.80,
                    categoria='Alimentos',
                    estoque_atual=30,
                    estoque_minimo=15
                ),
                Produto(
                    codigo_barras='7891910000197',
                    nome='Café em Pó 500g',
                    descricao='Café torrado e moído',
                    preco_venda=12.90,
                    preco_custo=8.50,
                    categoria='Alimentos',
                    estoque_atual=20,
                    estoque_minimo=5
                ),
                # Adicionando produto do exemplo da imagem
                Produto(
                    codigo_barras='7898927019217',
                    nome='SALGADINHO DORITOS 28G',
                    descricao='Salgadinho de milho',
                    preco_venda=4.50,
                    preco_custo=2.50,
                    categoria='Salgadinhos',
                    estoque_atual=100,
                    estoque_minimo=20
                )
            ]
            
            for produto in produtos_exemplo:
                db.session.add(produto)
            
            db.session.commit()
            
            mensagem = (
                "BANCO DE DADOS INICIALIZADO COM SUCESSO!\n"
                f"Admin: {admin_email} / {admin_senha}\n"
                f"Caixa: {caixa_email} / {caixa_senha}\n"
                "Anote e altere essas senhas no primeiro acesso."
            )
            print("=" * 50)
            print(mensagem)
            print("=" * 50)
            app.logger.warning(mensagem)
# =============================================================================
# EXTRATO DE ESTOQUE (MOVIMENTAÇÕES)
# =============================================================================
@app.route('/relatorios/extrato')
@login_required
def extrato_estoque():
    """Rota para o extrato detalhado de entrada e saída de produtos"""
    if not current_user.is_admin():
        flash('Acesso não autorizado!', 'danger')
        return redirect(url_for('vendas'))

    # Filtros
    data_inicio_str = request.args.get('inicio')
    data_fim_str = request.args.get('fim')
    produto_id_str = request.args.get('produto_id', '0')
    tipo_movimento_str = request.args.get('tipo', 'todos')

    produto_selecionado = 0
    try:
        produto_selecionado = int(produto_id_str)
    except ValueError:
        produto_selecionado = 0

    hoje_local = date.today()
    if not data_inicio_str:
        data_inicio_str = (hoje_local - timedelta(days=6)).strftime('%Y-%m-%d')
    if not data_fim_str:
        data_fim_str = hoje_local.strftime('%Y-%m-%d')

    try:
        data_inicio = datetime.strptime(data_inicio_str, '%Y-%m-%d').replace(hour=0, minute=0, second=0)
        data_fim = datetime.strptime(data_fim_str, '%Y-%m-%d').replace(hour=23, minute=59, second=59)
    except ValueError:
        data_fim = datetime.now().replace(hour=23, minute=59, second=59)
        data_inicio = (data_fim - timedelta(days=6)).replace(hour=0, minute=0, second=0)
        data_inicio_str = data_inicio.strftime('%Y-%m-%d')
        data_fim_str = data_fim.strftime('%Y-%m-%d')

    query = MovimentoEstoque.query.filter(
        MovimentoEstoque.data_movimento.between(data_inicio, data_fim)
    )

    if produto_selecionado > 0:
        query = query.filter(MovimentoEstoque.produto_id == produto_selecionado)
        
    if tipo_movimento_str != 'todos':
        query = query.filter(MovimentoEstoque.tipo_movimento == tipo_movimento_str)

    movimentos = query.order_by(MovimentoEstoque.data_movimento.desc()).all()
    produtos = Produto.query.order_by(Produto.nome).all()

    return render_template('extrato_estoque.html',
                           movimentos=movimentos,
                           data_inicio=data_inicio_str,
                           data_fim=data_fim_str,
                           produtos=produtos,
                           produto_selecionado=produto_selecionado,
                           tipo_selecionado=tipo_movimento_str)

if __name__ == '__main__':
    with app.app_context():
        db_path = os.path.join(app.instance_path, 'loja.db')
        os.makedirs(app.instance_path, exist_ok=True)
        if not os.path.exists(db_path):
            print(f"Banco de dados não encontrado em {db_path}. Inicializando...")
        else:
            print(f"Banco de dados encontrado em {db_path}.")

    # Garante tabelas e backup diário também em bancos já existentes
    init_db()

    # =========================================================
    # SERVIDOR PARA REDE MULTI-PDV
    # =========================================================
    import socket
    hostname = socket.gethostname()
    try:
        local_ip = socket.gethostbyname(hostname)
    except OSError:
        local_ip = '127.0.0.1'

    print("")
    print("=" * 55)
    print("  SISTEMA DE CAIXA - MODO REDE MULTI-PDV")
    print("=" * 55)
    print(f"  Acesse neste computador:  http://localhost:5000")
    print(f"  Acesse em outros PDVs:    http://{local_ip}:5000")
    print("  (outros PDVs devem estar na mesma rede Wi-Fi/LAN)")
    print("=" * 55)
    print("")

    # Em produção usa o servidor WSGI waitress (mais estável que o Flask dev).
    try:
        from waitress import serve
        print("Servidor: waitress")
        serve(app, host='0.0.0.0', port=5000, threads=8)
    except ImportError:
        print("Servidor: Flask (instale 'waitress' para produção)")
        app.run(
            host='0.0.0.0',       # Aceita conexões de qualquer IP da rede
            port=5000,
            debug=False,          # DESLIGADO em produção (mais estável)
            threaded=True,        # Atende múltiplos PDVs simultaneamente
            use_reloader=False,   # Evita dupla inicialização
        )
