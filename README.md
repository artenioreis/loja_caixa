# Sistema de Caixa (PDV) - Loja Caixa

![Python](https://img.shields.io/badge/Python-3.11+-blue?logo=python&logoColor=white)
![Flask](https://img.shields.io/badge/Flask-2.3.3-black?logo=flask&logoColor=white)
![Bootstrap](https://img.shields.io/badge/Bootstrap-5.1-purple?logo=bootstrap&logoColor=white)
![SQLite](https://img.shields.io/badge/SQLite-3-blue?logo=sqlite&logoColor=white)

Um sistema de Ponto de Venda (PDV) completo e responsivo, desenvolvido em Python com o micro-framework Flask. O projeto é focado na simplicidade e em fornecer as funcionalidades essenciais para a gestão de vendas e caixa de pequenos comércios.

Este repositório foi customizado para a **Paróquia Nossa Senhora das Graças, Pirambu**, incluindo o logotipo da instituição e informações de endereço no cupom de venda.

## 🚀 Funcionalidades Principais

O sistema é dividido em dois perfis de acesso (Administrador e Caixa), cada um com suas permissões específicas.

### Funcionalidades Gerais (Admin e Caixa)
* **Autenticação Segura:** Sistema de login com hash de senhas.
* **Controle de Caixa:** Fluxo completo de Abertura de Caixa (com saldo inicial) e Fechamento de Caixa (com conferência de valores).
* **PDV (Ponto de Venda):** Tela de vendas dinâmica:
    * Busca de produtos por Código de Barras ou ID do produto.
    * Visualização da imagem do produto durante a busca.
    * Carrinho de compras interativo (adicionar, remover itens).
    * Atalhos de teclado (`Enter` para adicionar, `F6` para finalizar, `F3` para cancelar).
* **Finalização de Venda:** Modal de pagamento com suporte a:
    * Dinheiro (com cálculo de troco).
    * Cartão.
    * PIX Online (Mercado Pago): gera o QR Code dinâmico e confirma o pagamento automaticamente.
    * PIX manual (QR Code estático) como alternativa quando o PIX online está desativado.
* **Impressão de Cupom:** Geração de um cupom não-fiscal formatado para impressão térmica.
* **Interface Responsiva:** O sistema se adapta a Desktops, Tablets e Celulares.
* **Menu Colapsável:** O menu lateral pode ser ocultado para maximizar o espaço da tela.

### Funcionalidades de Administrador
* **Dashboard:** Painel com estatísticas rápidas (Vendas do dia, produtos com estoque baixo, etc.).
* **Gestão de Produtos:** CRUD completo (Criar, Ler, Editar, Desativar) de produtos.
* **Upload de Imagens:** Suporte a upload de imagem de produto no cadastro.
* **Gestão de Usuários:** CRUD completo (Criar, Ler, Editar, Desativar) de usuários e seus perfis de acesso.
* **Relatórios de Vendas:** Página de relatórios com filtros avançados por:
    * Período (Data de Início e Fim).
    * Operador de Caixa.
    * Forma de Pagamento.

## 🛠️ Tecnologias Utilizadas

* **Backend:**
    * **Python 3**
    * **Flask:** Micro-framework web.
    * **Flask-SQLAlchemy:** ORM para manipulação do banco de dados.
    * **Flask-Login:** Gerenciamento de sessão e autenticação de usuários.
    * **Werkzeug:** Hash de senhas e upload de arquivos.
* **Frontend:**
    * **HTML5** e **CSS3**.
    * **Bootstrap 5:** Framework CSS para design responsivo (utilizado via CDN).
    * **Vanilla JavaScript:** Utilizado para toda a interatividade do PDV (Fetch API, manipulação de DOM).
    * **Jinja2:** Template engine do Flask.
    * **Font Awesome:** Biblioteca de ícones (utilizada via CDN).
* **Banco de Dados:**
    * **SQLite:** Banco de dados leve, ideal para aplicações locais e de pequeno porte.

## ⚙️ Instalação e Execução

Siga os passos abaixo para executar o projeto localmente.

1.  **Clone o repositório:**
    ```bash
    git clone [https://github.com/seu-usuario/loja_caixa.git](https://github.com/seu-usuario/loja_caixa.git)
    cd loja_caixa
    ```

2.  **Crie e ative um ambiente virtual (venv):**
    ```bash
    # Windows
    python -m venv venv
    .\venv\Scripts\activate
    
    # macOS/Linux
    python3 -m venv venv
    source venv/bin/activate
    ```

3.  **Instale as dependências:**
    ```bash
    pip install -r requirements.txt
    ```

4.  **Execute a aplicação:**
    ```bash
    python app.py
    ```
    O sistema inicia na porta `5000` usando o servidor **waitress** (produção). Se o waitress
    não estiver instalado, ele cai automaticamente no servidor embutido do Flask.
    Na primeira execução o banco `instance/loja.db` é criado automaticamente. Um backup
    diário do banco é gravado em `instance/backups/`.

5.  **Acesse o sistema:**
    Abra seu navegador e acesse: `http://127.0.0.1:5000`
    (ou `http://IP-DO-SERVIDOR:5000` em outro PDV da mesma rede)

    Para iniciar pelo ícone da bandeja do Windows, use `python tray_app.py`.

## 🔑 Credenciais e Variáveis de Ambiente

Em uma instalação nova, as senhas iniciais são **geradas aleatoriamente** e mostradas
no console e em `instance/logs/caixa_nsg.log`. Para definir as credenciais iniciais,
use as variáveis de ambiente antes da primeira execução:

| Variável | Função |
| --- | --- |
| `CAIXA_NSG_ADMIN_EMAIL` | E-mail do administrador inicial |
| `CAIXA_NSG_ADMIN_SENHA` | Senha do administrador inicial |
| `CAIXA_NSG_CAIXA_EMAIL` | E-mail do operador de caixa inicial |
| `CAIXA_NSG_CAIXA_SENHA` | Senha do operador de caixa inicial |
| `CAIXA_NSG_SECRET_KEY` | Chave de sessão (se omitida, é gerada em `instance/.secret_key`) |
| `CAIXA_NSG_DATABASE_URL` | URL do banco (padrão: `sqlite:///loja.db`) |
| `CAIXA_NSG_HTTPS=1` | Marca o cookie de sessão como `Secure` (use apenas com HTTPS) |
| `CAIXA_NSG_INSTANCE_DIR` | Pasta de dados/banco (usada pelo executável) |

> As senhas antigas `admin123`/`caixa123` não são mais criadas automaticamente.
> Bancos já existentes continuam com os usuários e senhas atuais.

## 💳 PIX Online (Mercado Pago)

O sistema suporta duas modalidades de PIX:

* **PIX Online (recomendado):** cria uma cobrança na API de Orders do Mercado Pago,
  exibe o QR Code e o código "copia e cola" no PDV e só registra a venda depois da
  confirmação do pagamento. A baixa de estoque acontece na mesma transação da venda.
* **PIX manual:** usa o QR Code estático de `static/images/qrcode_pix_loja.png`.
  O operador confirma a venda manualmente, como antes.

### Pagamento múltiplo com PIX

Na forma de pagamento **Múltiplo**, se a parte em PIX for maior que zero e o PIX
online estiver ativo, o Mercado Pago cobra **somente o valor digitado em "No PIX"**.
Exemplo: venda de R$ 20,00 com R$ 10,00 em dinheiro e R$ 10,00 em PIX — o QR Code é
gerado por R$ 10,00; a venda (R$ 20,00, sendo R$ 10,00 em dinheiro e R$ 10,00 em PIX)
só é registrada depois que esse PIX for confirmado. O dinheiro é recebido normalmente
no caixa e a soma dos valores continua validada (troco só pode sair da parte em dinheiro).

### Como configurar

1. Crie uma aplicação no [painel de desenvolvedores do Mercado Pago](https://www.mercadopago.com.br/developers/panel/app).
2. Copie o **Access Token de produção** (`APP_USR-...`). A Orders API **não aceita**
   credenciais que começam com `TEST-`.
3. No sistema, entre em **Configurações → PIX Online (Mercado Pago)** e informe:
   * Access Token;
   * e-mail do pagador (exigido pelo Mercado Pago);
   * tempo de expiração (mínimo de 30 minutos);
   * marque **Ativar PIX online no PDV**.
4. Salve. O aviso deve mostrar **Ativo**.
5. Faça uma venda de teste escolhendo PIX.

As credenciais ficam no banco local (`instance/loja.db`) e nunca são gravadas no
código-fonte. Também é possível configurar por variáveis de ambiente (têm prioridade):

| Variável | Função |
| --- | --- |
| `MP_ACCESS_TOKEN` | Access Token do Mercado Pago |
| `MP_PAYER_EMAIL` | E-mail do pagador enviado na cobrança |
| `MP_PIX_ATIVO` | `True`/`1` para ativar o PIX online |
| `MP_PIX_EXPIRACAO_MIN` | Expiração da cobrança em minutos (30 a 43200) |
| `MP_WEBHOOK_SECRET` | Assinatura secreta usada para validar o webhook |
| `MP_API_BASE` | URL da API (padrão `https://api.mercadopago.com`) |

### Confirmação do pagamento

O PDV consulta o status da cobrança a cada 4 segundos (`/api/pix/<referencia>/status`)
e finaliza a venda automaticamente quando o Mercado Pago retorna `processed`/`accredited`.
Isso funciona em rede local, sem precisar de URL pública.

Depois de gerar a cobrança, o botão **Imprimir QR Code** abre uma versão limpa do QR
(com valor, referência e validade) para imprimir e entregar ao cliente. Ele também
funciona com o QR Code estático quando o PIX online está desativado.

Opcionalmente, configure o webhook no painel do Mercado Pago apontando para
`https://SEU-DOMINIO/webhooks/mercadopago` (evento **Order**). O webhook exige HTTPS
e é útil para confirmações que chegam fora do PDV. Se `MP_WEBHOOK_SECRET` estiver
configurado, a assinatura `x-signature` é validada.

> **Atenção:** se o pagamento for aprovado e o estoque tiver acabado, a venda não é
> gravada e o Dashboard exibe um alerta vermelho. Nesse caso, faça o estorno no
> Mercado Pago ou registre a venda manualmente.

### Cancelamento e estorno

Ao cancelar uma venda em **Relatórios → Cupons de vendas**, se ela foi paga com PIX
online (integral ou parte PIX do múltiplo), o sistema estorna automaticamente no
Mercado Pago **somente o valor recebido via PIX** antes de restaurar o estoque. O valor
em dinheiro/cartão do múltiplo continua sendo tratado no caixa.

Se o estorno falhar (por exemplo, sem internet, fora do prazo de 90 dias ou em
pagamentos de teste/sandbox), a venda **não é cancelada automaticamente**: o sistema
mostra o motivo e oferece a opção **Cancelar venda sem estorno**, para o administrador
confirmar e depois devolver o valor manualmente no painel do Mercado Pago. Assim o
cupom não fica marcado como cancelado sem que o cliente tenha recebido o dinheiro de
volta. Vendas com PIX manual (QR estático) não têm estorno automático e o aviso é
exibido no cancelamento.

Depois de concluir o cancelamento, o sistema abre automaticamente o **Comprovante de
cancelamento** em uma janela de impressão (bobina de 57/58 mm), com os itens devolvidos
ao estoque, o total da venda e o resumo do estorno do PIX (valor, status, data,
referência e order do Mercado Pago). O mesmo comprovante pode ser reimpresso depois
pelo botão de impressão que aparece ao lado da etiqueta **Cancelada** na lista de
cupons.

### Teste (sandbox)

A Orders API do Mercado Pago **não aceita** o Access Token de teste antigo
(`TEST-...`). Para testar sem movimentar dinheiro real:

1. No painel do Mercado Pago, crie um **usuário de teste**
   (Painel → **Usuários de teste** / *Test users*) e entre na conta desse usuário.
2. Nessa conta de teste, crie/abra a aplicação e copie o **Access Token de produção**
   (`APP_USR-...`). É essa credencial de produção do usuário de teste que vale para o
   sandbox.
3. Use um e-mail de pagador pertencente ao usuário de teste.
4. Informe esse token no sistema e faça a venda de teste.

Se aparecer o erro `401 invalid_credentials` / "Test credentials are not supported",
o token salvo ainda é do tipo `TEST-`. Troque pelo token `APP_USR-...` descrito acima.
Para ir a produção, use as credenciais de produção da sua conta real e refaça uma
venda de teste.

## 🎨 Customização (Logo e PIX manual)

Para alterar o logo da empresa e o QR Code do PIX manual, substitua os arquivos na pasta `static/images/`:

* **Logo:** `static/images/logo_empresa.png`
* **QR Code PIX manual:** `static/images/qrcode_pix_loja.png`

---
