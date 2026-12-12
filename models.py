from database import db
from flask_login import UserMixin
from datetime import datetime
from werkzeug.security import generate_password_hash, check_password_hash

class Usuario(db.Model, UserMixin):
    # ... (código do Usuário existente - sem alteração) ...
    __tablename__ = 'usuarios'
    
    id = db.Column(db.Integer, primary_key=True)
    nome = db.Column(db.String(100), nullable=False)
    email = db.Column(db.String(100), unique=True, nullable=False)
    senha_hash = db.Column(db.String(200), nullable=False)
    perfil = db.Column(db.String(20), nullable=False)  # 'admin' ou 'caixa'
    ativo = db.Column(db.Boolean, default=True)
    # =======================================================
    #                 INÍCIO DA ALTERAÇÃO
    # =======================================================
    data_criacao = db.Column(db.DateTime, default=datetime.now) # Era utcnow
    # =======================================================
    #                  FIM DA ALTERAÇÃO
    # =======================================================
    
    # Relacionamento com vendas
    vendas = db.relationship('Venda', backref='operador', lazy=True)
    
    def set_senha(self, senha):
        """Gera hash da senha"""
        self.senha_hash = generate_password_hash(senha)
    
    def check_senha(self, senha):
        """Verifica se a senha está correta"""
        return check_password_hash(self.senha_hash, senha)
    
    def is_admin(self):
        """Verifica se o usuário é administrador"""
        return self.perfil == 'admin'

class Produto(db.Model):
    """
    Modelo para produtos do estoque
    """
    __tablename__ = 'produtos'
    
    id = db.Column(db.Integer, primary_key=True)
    codigo_barras = db.Column(db.String(50), unique=True, nullable=False)
    nome = db.Column(db.String(200), nullable=False)
    descricao = db.Column(db.Text)
    preco_venda = db.Column(db.Float, nullable=False)
    preco_custo = db.Column(db.Float, nullable=False)
    categoria = db.Column(db.String(100))
    estoque_atual = db.Column(db.Integer, default=0)
    estoque_minimo = db.Column(db.Integer, default=0)
    ativo = db.Column(db.Boolean, default=True)
    # =======================================================
    #                 INÍCIO DA ALTERAÇÃO
    # =======================================================
    data_criacao = db.Column(db.DateTime, default=datetime.now) # Era utcnow
    data_atualizacao = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now) # Era utcnow
    # =======================================================
    #                  FIM DA ALTERAÇÃO
    # =======================================================
    
    # NOVO CAMPO PARA IMAGEM
    imagem_url = db.Column(db.String(200), nullable=True) # Armazena o caminho relativo da imagem
    
    # Relacionamento com itens de venda
    itens_venda = db.relationship('ItemVenda', backref='produto', lazy=True)

class Venda(db.Model):
    # ... (código da Venda existente - sem alteração) ...
    __tablename__ = 'vendas'
    
    id = db.Column(db.Integer, primary_key=True)
    numero_venda = db.Column(db.String(20), unique=True, nullable=False)
    # =======================================================
    #                 INÍCIO DA ALTERAÇÃO
    # =======================================================
    data_venda = db.Column(db.DateTime, default=datetime.now) # Era utcnow
    # =======================================================
    #                  FIM DA ALTERAÇÃO
    # =======================================================
    valor_total = db.Column(db.Float, nullable=False)
    valor_pago = db.Column(db.Float, nullable=False)
    troco = db.Column(db.Float, nullable=False)
    forma_pagamento = db.Column(db.String(20), nullable=False)  # 'dinheiro', 'cartao', 'pix', 'multiplo'
    
    # NOVOS CAMPOS PARA PAGAMENTO MÚLTIPLO
    valor_dinheiro = db.Column(db.Float, default=0.0)
    valor_cartao = db.Column(db.Float, default=0.0)
    valor_pix = db.Column(db.Float, default=0.0)
    
    status = db.Column(db.String(20), default='finalizada')  # 'finalizada', 'cancelada'
    data_cancelamento = db.Column(db.DateTime, nullable=True)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    
    # Relacionamento com itens de venda
    itens = db.relationship('ItemVenda', backref='venda', lazy=True, cascade='all, delete-orphan')

class ItemVenda(db.Model):
    # ... (código do ItemVenda existente - sem alteração) ...
    __tablename__ = 'itens_venda'
    
    id = db.Column(db.Integer, primary_key=True)
    venda_id = db.Column(db.Integer, db.ForeignKey('vendas.id'), nullable=False)
    produto_id = db.Column(db.Integer, db.ForeignKey('produtos.id'), nullable=False)
    quantidade = db.Column(db.Integer, nullable=False)
    preco_unitario = db.Column(db.Float, nullable=False)
    subtotal = db.Column(db.Float, nullable=False)


class PagamentoPix(db.Model):
    """
    Sessão de pagamento PIX online (Mercado Pago Orders API).

    O carrinho fica guardado aqui até o Mercado Pago confirmar o pagamento.
    Só quando o pagamento é aprovado é que a Venda, os itens e a baixa de
    estoque são criados (em uma única transação).
    """
    __tablename__ = 'pagamentos_pix'

    id = db.Column(db.Integer, primary_key=True)
    referencia = db.Column(db.String(40), unique=True, nullable=False)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    venda_id = db.Column(db.Integer, db.ForeignKey('vendas.id'), nullable=True)

    valor_total = db.Column(db.Float, nullable=False)
    itens_json = db.Column(db.Text, nullable=False)
    # Rateio do pagamento (PIX integral ou múltiplo com PIX parcial).
    # Fica nulo em registros antigos, que são tratados como PIX integral.
    pagamento_json = db.Column(db.Text, nullable=True)
    orcamento_origem_id = db.Column(db.Integer, nullable=True)

    provedor = db.Column(db.String(20), nullable=False, default='mercadopago')
    order_id = db.Column(db.String(64), unique=True, nullable=True)
    status_mp = db.Column(db.String(30), nullable=True)
    status_detalhe = db.Column(db.String(40), nullable=True)
    qr_code = db.Column(db.Text, nullable=True)
    qr_code_base64 = db.Column(db.Text, nullable=True)
    ticket_url = db.Column(db.String(500), nullable=True)
    erro = db.Column(db.String(255), nullable=True)
    expira_em = db.Column(db.DateTime, nullable=True)
    criado_em = db.Column(db.DateTime, default=datetime.now)
    atualizado_em = db.Column(db.DateTime, default=datetime.now, onupdate=datetime.now)

    usuario = db.relationship('Usuario', backref='pagamentos_pix')
    venda = db.relationship('Venda', backref='pagamento_pix')

class Configuracao(db.Model):
    __tablename__ = 'configuracoes'
    
    id = db.Column(db.Integer, primary_key=True)
    chave = db.Column(db.String(50), unique=True, nullable=False)
    valor = db.Column(db.String(200), nullable=False)

class MovimentoCaixa(db.Model):
    # ... (código do MovimentoCaixa existente - sem alteração) ...
    __tablename__ = 'movimento_caixa'
    
    id = db.Column(db.Integer, primary_key=True)
    # =======================================================
    #                 INÍCIO DA ALTERAÇÃO
    # =======================================================
    data_abertura = db.Column(db.DateTime, default=datetime.now) # Era utcnow
    # =======================================================
    #                  FIM DA ALTERAÇÃO
    # =======================================================
    data_fechamento = db.Column(db.DateTime)
    saldo_inicial = db.Column(db.Float, nullable=False)
    saldo_final = db.Column(db.Float)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    status = db.Column(db.String(20), default='aberto')  # 'aberto', 'fechado'
    
    # Relacionamento com usuário
    usuario = db.relationship('Usuario', backref='movimentos_caixa')

class MovimentoEstoque(db.Model):
    """
    Tabela para registrar histórico de entrada, saída, devolução e ajuste de estoque.
    """
    __tablename__ = 'movimento_estoque'

    id = db.Column(db.Integer, primary_key=True)
    produto_id = db.Column(db.Integer, db.ForeignKey('produtos.id'), nullable=False)
    quantidade = db.Column(db.Integer, nullable=False)
    tipo_movimento = db.Column(db.String(20), nullable=False) # 'entrada', 'saida', 'devolucao', 'ajuste'
    data_movimento = db.Column(db.DateTime, default=datetime.now)
    usuario_id = db.Column(db.Integer, db.ForeignKey('usuarios.id'), nullable=False)
    referencia_id = db.Column(db.Integer, nullable=True) # Ex: venda_id se for de venda
    observacao = db.Column(db.String(255), nullable=True)

    # Relacionamentos
    produto = db.relationship('Produto', backref='movimentos_estoque')
    usuario = db.relationship('Usuario', backref='movimentos_estoque')