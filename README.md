# AlpSync SaaS — Fases 1 a 4 (base multi-cliente + Pix Mercado Pago + WhatsApp Evolution API + e-mail SMTP)

Um único sistema atende todos os clientes, sem duplicar o painel:

| Endereço | O que é |
|---|---|
| `alpsync.xyz` | Site de vendas, cadastro, login e área do cliente |
| `admin.alpsync.xyz` | Administrador do sistema (clientes, painéis, planos, vendas, integrações) |
| `<código-aleatório>.alpsync.xyz` | Painel individual de um cliente (o painel XUI One já validado, isolado por `panel_id`) |

Referências: especificação em
`~/workspace/goals/xui-one-vod-synchronizer/files/alpsync-saas-especificacao/`
e protótipo aprovado (`prototipo-do-saas`). Decisões do Alan já aplicadas:
sem teste grátis, preços só pelos planos criados no admin, cliente pode ter
vários painéis, avisos de vencimento 5/3/1 dia, no dia e vencido.

## O que a Fase 1 entrega

- **Roteamento por Host** num único app FastAPI (`app/main.py`): raiz, admin
  e subdomínio do painel; código desconhecido → página de não encontrado;
  cada API só responde na sua frente. Em desenvolvimento, `admin.localhost`
  e `<código>.localhost` funcionam sem DNS, e
  `ALPSYNC_ALLOW_HOST_OVERRIDE=1` permite simular o Host pelo header
  `X-Alpsync-Host` (testes).
- **Banco do sistema** via SQLAlchemy (`app/models.py`): PostgreSQL em
  produção, SQLite local pela mesma camada. Contas (nome, e-mail, CPF
  validado, WhatsApp, senha com hash PBKDF2), planos, painéis (código único,
  dono, plano, vencimento, status), pagamentos (Pix Mercado Pago na fase 2; confirmação
  manual no admin continua disponível),
  configurações do sistema (segredos com Fernet), log de mensagens e
  auditoria.
- **Painel do cliente** (`app/panel_api.py` + `app/panel/`): os mesmos
  endpoints, telas e módulos do painel atual (Conexão manual/automática,
  Servidores, Filmes/Séries/Canais, Montar canais, Ferramentas — EPG,
  Trocar links/credenciais/capas, Renomear, Organizar categorias, Jogos do
  dia — Log, Relatório, Telegram, sincronia automática e Jogos do dia
  automático), reaproveitados sem reescrita. A diferença é o escopo: o
  objeto `db` é um proxy para o `TenantDB(panel_id)` (`app/tenant_db.py`),
  e **toda** configuração, conexão, job, log, snapshot e staging é filtrado
  por `panel_id`. Login próprio de cada painel (com bloqueio após 5 erros),
  sessão escopada ao painel.
- **Painel vencido/bloqueado**: a raiz do subdomínio mostra a tela de
  renovação e as APIs respondem 402; configurações preservadas. Renovação
  soma o período ao vencimento atual (sem perder dias pagos); se já venceu,
  conta da confirmação.
- **Compra/renovação**: pedido registrado como pagamento pendente;
  confirmação (Pix automático ou manual no admin) cria o painel com código
  aleatório de 10 caracteres e usuário `admin` com senha temporária mostrada
  uma única vez, ou estende o vencimento. A confirmação é **idempotente** —
  a fase 2 (webhook Mercado Pago) chama a mesma função. O dono pode
  redefinir a senha do painel na área do cliente; o admin nunca vê senha de
  cliente.
- **Site de vendas**: apresentação, funcionalidades, como funciona, planos
  vindos do banco (plano criado/ativado no admin aparece na hora; inativo
  some), FAQ, cadastro e login.
- **Área do cliente**: painéis (endereço, plano, vencimento, status),
  abrir painel, comprar outro, renovar, redefinir senha do painel,
  histórico de pagamentos e dados da conta.
- **Admin**: login pelo e-mail (usuário antigo aceito na transição;
  recuperação de senha por e-mail — ver seção própria abaixo),
  dashboard (clientes, painéis, ativos, perto de
  vencer, vencidos, aguardando, vendas, receita, próximos vencimentos),
  clientes, painéis (bloquear/desbloquear/estender), vendas (confirmar/
  cancelar), planos (criar/editar/ativar — publica na hora no site),
  integrações (Mercado Pago, Evolution API/WhatsApp com a régua de avisos,
  e-mail SMTP, suporte — telas prontas, segredos criptografados e nunca
  exibidos), mensagens e auditoria.
- **Agendador** (`app/scheduler.py`, verificação a cada 30 s): por painel
  ativo, sincronia automática e Jogos do dia automático nos horários
  salvos; avisos de vencimento enfileirados uma vez por marco
  (WhatsApp enviado na fase 3; e-mail enviado na fase 4).
  Sincronias entram numa **fila com limite global**
  (`ALPSYNC_MAX_CONCURRENT_SYNCS`, padrão 4 por processo) para muitos
  clientes não travarem a máquina.
- **Migração do painel atual** (`app/import_panel_db.py`): importa
  usuários, conexão XUI (senha recriptografada), configurações (incl.
  Telegram/SSH), jobs, logs e snapshot do SQLite de instalação única para
  um painel do SaaS.

Fora destas fases (próxima): deploy em produção (fase 5).

## O que a Fase 2 entrega (Pix Mercado Pago)

- **Checkout Pix** na área do cliente (`app/pix_checkout.py` +
  `app/mercadopago.py`): comprar painel novo ou renovar cria o pedido
  com o valor **sempre do plano no servidor** (preço vindo do
  navegador é ignorado), chama `POST /v1/payments`
  (`payment_method_id=pix`, pagador com e-mail e CPF da conta,
  `external_reference` = id do pedido, `notification_url` = webhook)
  e guarda QR Code, copia e cola e vencimento da cobrança. A tela de
  pagamento mostra QR, copia e cola com botão de copiar, valor, plano
  e contagem regressiva, confere o status sozinha a cada 5 segundos e
  tem o botão **"Já paguei, verificar"**.
- **Webhook** público na raiz (`POST /webhooks/mercadopago`): valida a
  assinatura `x-signature` (HMAC com o segredo configurado) e confirma
  com `GET /v1/payments/{id}` — o corpo da notificação sozinho nunca
  libera nada. Aprovado chama a confirmação idempotente da fase 1
  (webhook duplicado não cria dois painéis nem estende duas vezes),
  conferindo valor e referência antes de liberar. Tudo registrado na
  auditoria. Se o webhook não chegar, a conferência de reserva
  (tela/botão) consulta a API e ativa do mesmo jeito.
- **Cobrança vencida**: validade configurável no admin
  (30 min a 30 dias, padrão 30 min); vencida sem pagar, o cliente gera
  um novo Pix para o **mesmo pedido**, sem duplicar painel. Renovação
  usa o mesmo fluxo, ligada ao painel existente, somando o período ao
  vencimento na aprovação.
- **Admin → Integrações → Mercado Pago**: access token e segredo do
  webhook criptografados com Fernet, mostrados mascarados (em branco
  mantém o salvo), validade do Pix e botão **Testar conexão**
  (chamada leve à API, só com token salvo). Sem token configurado, a
  compra cai no pedido manual da fase 1.
- **Fila de mensagens**: cada cobrança deixa QR + copia e cola em
  `message_log` (`marco=pix_charge`, payload JSON) nos dois canais
  — WhatsApp (fase 3) e e-mail (fase 4); regenerar atualiza as
  mesmas mensagens e as reenfileira (é um QR novo, mesmo se as
  anteriores já foram enviadas).

Para testar com Pix de verdade, o Alan precisa: conta vendedora no
Mercado Pago com chave Pix cadastrada, aplicação criada no painel de
desenvolvedores do Mercado Pago, colar o **access token** e o
**segredo do webhook** em Admin → Integrações (nunca no código nem no
chat) e cadastrar o webhook `https://alpsync.xyz/webhooks/mercadopago`
na aplicação. Nenhum token real entra no código nem nos testes.

## O que a Fase 3 entrega (WhatsApp via Evolution API)

- **Cliente Evolution API v2** (`app/evolution.py`): criar instância
  (`POST /instance/create`), QR de pareamento
  (`GET /instance/connect/{instância}`), texto por
  `POST /message/sendText/{instância}`, imagem (QR do Pix em base64)
  por `POST /message/sendMedia/{instância}` e estado por
  `GET /instance/connectionState/{instância}`, sempre com o header
  `apikey`. URL, instância e API key vêm das configurações do admin
  (chave criptografada com Fernet, mascarada, em branco mantém a
  salva); timeout de 20 s e erros claros em pt-BR, sem nunca vazar a
  API key em resposta, log ou registro.
- **Processador da fila** (`app/whatsapp.py`): consome o `message_log`
  (`channel=whatsapp`) com mensagens em pt-BR — boas-vindas (endereço
  do painel e orientação de definir/consultar o acesso na área do
  cliente; **a senha temporária nunca vai por WhatsApp**), renovação
  (novo vencimento), cobrança Pix (resumo com plano/valor/validade,
  QR como imagem e copia e cola em texto separado) e avisos de
  vencimento 5/3/1 dia, no dia e vencido (com orientação de renovação
  na área do cliente e, quando já houver cobrança Pix de renovação
  pendente e válida, o QR dela como imagem + copia e cola junto).
  Os textos são **modelos editáveis no admin**, com marcadores
  (`{nome}`, `{primeiro_nome}`, `{painel}`, `{codigo}`,
  `{vencimento}`, `{valor}`, `{plano}`, `{dias}`,
  `{link_renovacao}`, `{pix_copia_e_cola}`); modelo vazio volta ao
  padrão e a senha do painel não é marcador. Marca `sent` (+ `sent_at`), `failed` com o
  erro registrado ou `skipped` quando não faz mais sentido enviar
  (Pix já pago/cancelado/vencido, aviso de vencimento que já mudou).
- **Retry seguro**: falha repete no máximo 5 tentativas, com espera
  crescente (2, 4, 8, 16 min); mensagem `sent` nunca reenvia; cada
  mensagem é reivindicada com UPDATE condicional
  (`status`+`attempts`), então dois workers não enviam a mesma
  mensagem, e uma reivindicação abandonada há mais de 10 min pode
  ser retomada. Colunas novas em `message_log` (`attempts`,
  `last_attempt_at`, `last_error`) entram por migração aditiva
  simples, compatível com SQLite e PostgreSQL.
- **Agendador**: a cada verificação (30 s) processa até 20 mensagens
  WhatsApp pendentes, depois de enfileirar os avisos. Sem Evolution
  configurada (ou com o envio pausado no admin), nada é tentado e
  tudo fica `queued` sem consumir tentativa; falha de envio nunca
  quebra compra, renovação, sincronias, Jogos do dia ou avisos.
  **Anti-bloqueio**: só mensagens transacionais, intervalo entre
  envios configurável (padrão 2 s) e teto diário configurável
  (padrão 200/dia, 0 = sem teto; atingido, o resto espera o dia
  seguinte na fila).
- **Admin → Integrações → WhatsApp**: URL, instância e API key
  (criptografada/mascarada), liga/desliga do envio, intervalo e teto
  diário, modelos das mensagens, botão **Conectar / mostrar QR Code**
  (cria a instância se preciso e exibe o QR de pareamento para
  escanear com o número dedicado; já conectado, mostra o estado),
  **Ver estado** (conexão, fila, enviadas hoje), **Enviar pendentes
  agora**, **Testar conexão** e **Enviar teste** para um número
  informado, usando a configuração já salva; resultado claro na tela
  e registrado na auditoria. A tela de Mensagens mostra status,
  tentativas e último erro de cada mensagem.

Para testar com WhatsApp de verdade, o Alan precisa: um **número de
WhatsApp dedicado** (a Evolution usa a conexão tipo WhatsApp Web,
não oficial — número pessoal corre risco de restrição/banimento),
subir a Evolution pelo compose preparado (ver plano de deploy),
preencher **URL** (`http://localhost:8080`), **instância** (ex.:
`alpsync`) e **API key** em Admin → Integrações → WhatsApp (nunca no
código nem no chat), salvar, clicar em **Conectar / mostrar QR Code**
e escanear com o número dedicado, depois **Testar conexão** +
**Enviar teste** para o próprio número. Nenhuma chave nem número real
entra no código nem nos testes (Evolution mockada).

## O que a Fase 4 entrega (e-mail transacional via SMTP)

- **SMTP padrão configurável** (`app/email_delivery.py`): Admin →
  Integrações → E-mail tem servidor, porta, segurança (STARTTLS
  587 / SSL-TLS 465 / sem criptografia só em rede interna),
  usuário, senha (criptografada com Fernet, mascarada, em branco
  mantém a salva), nome e endereço do remetente, liga/desliga do
  envio, **Enviar teste** para um endereço informado, **Ver
  estado** (configuração + fila) e **Enviar pendentes agora**.
  Funciona com servidor próprio ou serviço de envio (Amazon SES,
  Gmail/Google Workspace etc.) só mudando a configuração —
  servidor sem autenticação usa usuário/senha em branco.
- **E-mails em pt-BR, HTML + texto puro**: HTML na identidade
  visual do painel (fundo escuro, cartão, botão verde-água) e
  versão em texto no mesmo envio (`multipart/alternative`). Tipos:
  confirmação de conta (link com token, 48 h), compra confirmada
  (endereço do painel e vencimento, **sem senha**), cobrança Pix
  (QR como imagem inline `cid:` + copia e cola), renovação
  confirmada, avisos de vencimento 5/3/1 dia, no dia e vencido
  (com QR + copia e cola junto quando já houver cobrança de
  renovação pendente e válida, como no WhatsApp) e redefinição de
  senha da conta (link com token, 1 h). **Modelos editáveis no
  admin** (assunto + corpo), com os mesmos marcadores do WhatsApp
  (`{nome}`, `{primeiro_nome}`, `{painel}`, `{codigo}`,
  `{vencimento}`, `{valor}`, `{plano}`, `{dias}`,
  `{link_renovacao}`, `{pix_copia_e_cola}`) mais
  `{link_confirmacao}` e `{link_redefinicao}`; modelo vazio volta
  ao padrão e a senha do painel não é marcador.
- **Tokens seguros** (tabela `account_tokens`): o token bruto
  nunca é gravado — a fila guarda só o id do token e, no momento
  do envio, o sistema gera o token, grava **só o hash** + validade
  e monta o link (repetição de envio gera um token novo; vale o
  link do e-mail mais recente). Uso único, com validade, e um
  pedido novo revoga os anteriores. A confirmação marca
  `email_confirmed` ao clicar no link (tela com botão, para
  leitor de e-mail não consumir o token sozinho) e **não bloqueia
  login nem compra** antes disso; a área do cliente mostra o aviso
  com **Reenviar e-mail de confirmação**. "Esqueci minha senha"
  (tela de login) responde sempre de forma genérica, sem revelar
  se o e-mail tem conta; trocar a senha derruba as sessões abertas
  da conta. Anti-spam simples: um pedido por minuto por conta/tipo.
- **Mesma fila** (`message_log`, `channel=email`): o agendador
  processa a cada verificação (30 s, até 20 por vez), marca
  `sent`/`failed` com erro registrado (sem a senha SMTP) ou
  `skipped` quando não faz mais sentido (Pix pago/cancelado/
  vencido, vencimento que mudou, conta já confirmada, token já
  usado/revogado), retry de no máximo 5 tentativas com espera
  crescente e reivindicação segura entre workers, igual ao
  WhatsApp. Sem SMTP configurado (ou envio pausado), tudo fica
  `queued` sem consumir tentativa — **e-mail fora do ar nunca
  quebra cadastro, compra ou renovação**. A régua de vencimento
  enfileira e-mail junto com o WhatsApp, uma vez por marco.

### E-mail na implantação: não cair em spam

O Alan precisa decidir a forma de envio antes da produção:

- **Recomendado: serviço de envio** (ex.: Amazon SES, ou o
  SMTP do Google Workspace se ele já tiver). Entrega muito mais
  confiável, reputação pronta e custo baixo por e-mail
  transacional; o sistema só precisa de host/porta/usuário/senha
  no admin. No SES, verificar o domínio `alpsync.xyz` e sair do
  modo sandbox antes de abrir as vendas.
- **Servidor próprio** (Postfix na máquina) é possível e o
  sistema fala com ele do mesmo jeito, mas IP novo sem reputação
  cai em spam com facilidade e exige cuidar de fila, bounces e
  listas de bloqueio. Só vale se houver um motivo forte.
- **Registros DNS no Cloudflare** (uma vez, na implantação),
  para o domínio `alpsync.xyz`:
  - **SPF** (TXT na raiz): autoriza quem pode enviar pelo
    domínio — ex. SES: `v=spf1 include:amazonses.com ~all`
    (ajustar ao serviço escolhido; um único registro SPF).
  - **DKIM** (CNAMEs que o serviço de envio fornece): assina
    cada e-mail; publicar todos os registros que o serviço
    pedir e aguardar a verificação dele.
  - **DMARC** (TXT em `_dmarc`): começar observando, ex.
    `v=DMARC1; p=none; rua=mailto:dmarc@alpsync.xyz`, e apertar
    para `p=quarantine`/`p=reject` depois de confirmar que
    SPF/DKIM estão alinhados.
  - Remetente num endereço do domínio (ex.:
    `nao-responda@alpsync.xyz`), coerente com SPF/DKIM — enviar
    como Gmail/Outlook pessoal pelo SMTP de outro serviço quebra
    o alinhamento e cai em spam.
- Depois de configurar: salvar no admin, **Enviar teste** para
  um Gmail e um Outlook/Hotmail, conferir caixa de entrada (não
  spam) e testar o fluxo completo (cadastro → confirmação →
  compra → Pix → renovação → esqueci a senha). Nenhuma credencial
  real entra no código nem nos testes (SMTP simulado).

## Administrador: login por e-mail e recuperação de senha

- **Login pelo e-mail** é o caminho principal em
  `admin.alpsync.xyz`; o usuário antigo continua aceito durante a
  transição (administrador criado antes de ter e-mail). Bloqueio
  após 5 tentativas erradas (30 s, mesmo padrão do painel do
  cliente) e resposta genérica que não revela se o e-mail existe.
- **"Esqueci minha senha"** na tela de login do admin: resposta
  sempre genérica, um pedido por minuto, e o link de redefinição
  (1 h, uso único, só o hash no banco — tabela `admin_tokens`,
  mesmo mecanismo da conta do cliente) vai pela mesma fila/SMTP,
  com modelo editável em Admin → Integrações → E-mail
  ("Redefinição de senha do administrador", marcador
  `{link_redefinicao}`) e link para o endereço do admin. Trocar a
  senha derruba as sessões abertas do admin. Tudo registrado na
  auditoria, sem token nem senha. Sem SMTP configurado, o e-mail
  fica na fila — configure o SMTP (nosso servidor de e-mail)
  antes de depender da recuperação.
- **Administrador antigo sem e-mail** cadastra o e-mail em
  **Admin → Minha conta**, confirmando a senha atual; a partir
  daí entra pelo e-mail e pode recuperar a senha. A coluna de
  e-mail entra por migração aditiva (com índice único), sem
  perder o admin já criado.
- **Criação**: na primeira subida, `ALPSYNC_ADMIN_EMAIL` +
  `ALPSYNC_ADMIN_PASSWORD` (o `ALPSYNC_ADMIN_USER` é opcional;
  se o admin já existir pelo usuário e ainda não tiver e-mail, o
  e-mail informado é cadastrado sem redefinir a senha). Depois:
  `.venv/bin/python -m app.create_admin voce@exemplo.com` (cria ou
  redefine a senha; a senha é pedida no terminal).

## Rodar localmente

```bash
cd ~/workspace/alpsync-saas
python3 -m venv .venv
.venv/bin/pip install -r requirements.txt
ALPSYNC_ADMIN_EMAIL=voce@exemplo.com ALPSYNC_ADMIN_PASSWORD='troque-esta-senha' \
  .venv/bin/uvicorn app.main:app --port 8010
```

- Site/área do cliente: <http://localhost:8010>
- Admin: <http://admin.localhost:8010>
- Painel do cliente: `http://<código>.localhost:8010` (código criado ao
  confirmar uma compra no admin)

Sem `ALPSYNC_DATABASE_URL`, usa SQLite em `data/alpsync.db`. Para criar ou
redefinir o administrador depois:
`.venv/bin/python -m app.create_admin voce@exemplo.com`
(a senha é pedida no terminal).

Testes (não precisam de rede nem de XUI):

```bash
.venv/bin/pip install pytest httpx
.venv/bin/python -m pytest tests/ -q
```

Cobrem: cadastro → compra → ativação manual → painel com código e
vencimento; isolamento entre dois painéis (config, conexão, jobs, logs,
staging, sessão); vencido bloqueia e renovação estende; plano do admin
aparece no site (inativo não); roteamento por Host nas três frentes +
código desconhecido + APIs fora da frente; código de conexão automática
identificando o painel dono; avisos de vencimento sem duplicar; importação
do painel antigo. Fase 2 (API do Mercado Pago simulada, sem token real):
cobrança de compra/renovação com QR e copia e cola, webhook válido
aprovando uma única vez, assinatura inválida recusada, renovação sem
perder dias, cobrança vencida gerando novo Pix no mesmo pedido, valor
adulterado ignorado, erro da API sem criar painel, "já paguei" como
reserva, Pix na fila de mensagens e configuração mascarada no admin.
Fase 3 (Evolution API simulada, sem chave nem número real): cliente
(endpoints/payloads/header, criar/conectar instância com QR, erro sem
vazar a chave), welcome sem senha, renovação, régua completa
5/3/1/0/vencido sem duplicar, aviso com QR da cobrança de renovação
pendente, Pix com imagem + copia e cola, modelos editáveis
renderizados com nome/painel/vencimento, sem configuração mantém na
fila, erro marca `failed` com retry e espera, `sent` não reenvia,
Pix pago/vencido não envia, WhatsApp fora não impede ativação/
renovação, intervalo entre envios e teto diário, agendador processa
a fila e admin (QR de pareamento, estado, testar conexão, mensagem
de teste, chave mascarada, exige login). Fase 4 (SMTP simulado, sem
credencial real): transporte SSL/STARTTLS/sem criptografia com
login e erro sem vazar a senha, configuração mascarada + e-mail de
teste no admin, confirmação de conta (link válido confirma sem
bloquear login/compra, vencido/reusado recusado, reenvio),
redefinição de senha completa (resposta genérica, uso único,
validade, sessões derrubadas, só o hash no banco), compra/Pix com
QR inline/renovação/régua 5/3/1/0/vencido com assunto e conteúdo
certos em HTML e texto, modelos editáveis renderizados, fila com
retry limitado, sem SMTP mantém na fila e depois envia, e-mail
fora não impede cadastro/compra/renovação e agendador enfileirando
e-mail junto do WhatsApp uma vez por marco. Administrador por
e-mail (SMTP simulado): login pelo e-mail e pelo usuário antigo,
recuperação completa (link na fila, só o hash no banco, uso
único, sessões derrubadas), token vencido recusado, e-mail
desconhecido com resposta genérica e nenhum e-mail enfileirado,
admin antigo cadastrando o e-mail e passando a entrar por ele,
bloqueio após tentativas erradas, limite de pedidos de
recuperação, modelo editável e criação do admin já pelo e-mail.
Total: 58 testes.

## Plano de deploy (fase 5 — nada disso foi aplicado ainda)

O painel atual continua rodando em `alpsync.xyz` até a virada aprovada pelo
Alan. A virada, em ordem:

1. **Máquina de produção** mais robusta (referência inicial: 4–8 núcleos,
   16–32 GB RAM, SSD), PostgreSQL, usuário de sistema `alpsync`, código em
   `/opt/alpsync-saas`, `.env` a partir de `deploy/env.example` (sem segredo
   no repositório), serviço `deploy/alpsync-saas.service` (uvicorn 2
   workers atrás do Nginx).
2. **DNS curinga** na Cloudflare: registro `*` apontando para a máquina
   (proxy ligado), mantendo raiz e `admin` — vender painel novo não exige
   mexer em DNS. **SSL curinga** `*.alpsync.xyz`: Universal SSL da
   Cloudflare na borda + certificado de origem curinga para o modo Full
   (strict), ou Let's Encrypt DNS-01. Nginx com
   `deploy/nginx-alpsync-saas.conf` (`server_name` curinga, `Host`
   preservado).
3. **Evolution API (WhatsApp)**: na mesma máquina, com
   `deploy/evolution-compose.yml` (Evolution + Postgres + Redis
   próprios, API só em `127.0.0.1:8080`, nada exposto na internet):
   `cd deploy && cp evolution.env.example .env` (gerar
   `EVOLUTION_API_KEY` e `EVOLUTION_POSTGRES_PASSWORD` longos e
   aleatórios na máquina), `docker compose -f evolution-compose.yml
   up -d`. Depois, no admin do SaaS, URL `http://localhost:8080`,
   instância e a mesma API key, salvar e escanear o QR Code com o
   **número dedicado** (conexão não oficial: risco de
   restrição/banimento se houver abuso — por isso só mensagens
   transacionais, com intervalo e teto diário). Backup dos volumes
   (`evolution_instances`, `evolution_pgdata`) junto com o do SaaS.
4. **E-mail (SMTP)**: decidir serviço de envio (recomendado, ex.:
   Amazon SES ou Google Workspace) versus servidor próprio;
   verificar o domínio no serviço, publicar **SPF, DKIM e DMARC**
   do `alpsync.xyz` na Cloudflare (detalhes na seção da fase 4),
   preencher servidor/porta/segurança/usuário/senha/remetente em
   Admin → Integrações → E-mail, enviar teste para Gmail e
   Outlook/Hotmail e confirmar que não cai em spam antes de abrir
   as vendas.
5. **Subida em paralelo**: SaaS primeiro num endereço de teste
   (ex.: porta/host temporário), com backup do banco e da chave Fernet;
   criar o administrador, criar os planos reais no admin e testar o fluxo
   completo (cadastro → confirmação de e-mail → compra → confirmação →
   painel no subdomínio → conexão automática no XUI de teste →
   esqueci a senha).
6. **Migração do painel do Alan**: criar a conta dele e um painel no SaaS,
   importar o banco atual com
   `python -m app.import_panel_db --panel-code <código> --old-db /opt/painel-xui-one/data/panel.db --old-fernet-key /opt/painel-xui-one/data/.fernet.key`,
   conferir conexão/configs/jobs no subdomínio dele e só então desligar os
   automáticos do painel antigo (sincronia 03:00/04:00 e Jogos do dia
   05:00 passam a rodar pelo SaaS, nos mesmos horários salvos).
7. **Virada da raiz**: Nginx passa a entregar raiz = site de vendas,
   `admin.` = administrador e subdomínios = painéis. O painel antigo fica
   parado como reserva (backup) por um período, sem receber tráfego.
8. **Operação**: backups automáticos do PostgreSQL + chave Fernet (com
   restauração testada), monitoramento de disco/memória/fila, atualização
   com backup prévio e aviso ao Alan, como já combinado.

Pré-requisitos do Alan para a implantação: registro curinga na
Cloudflare, token do Mercado Pago (conta com Pix), número de WhatsApp
dedicado para a Evolution API, decisão do envio de e-mail (serviço
de envio ou servidor próprio, com SPF/DKIM/DMARC no DNS) e decisão
da máquina de produção.

## Novidades e atualização segura

A atualização é abrangente: um código só para todos os painéis, o
cliente não aplica nada. Para ele saber o que mudou, o painel tem o
botão **Novidades** com selo de não lidas; marcar como lido vale só
para aquele painel. O administrador cadastra a novidade em
Admin → Novidades (título, texto simples, data), para todos ou só
para um painel de teste primeiro, liberando para todos depois —
assim função grande nasce em teste e só então abre para todos.

O reinício do serviço nunca pode derrubar sincronia ou função
pesada de cliente no meio. Antes de reiniciar, o deploy confere a
trava de atualização segura (`app/deploy_guard.py`): havendo job
pesado em andamento em qualquer painel, o reinício é recusado ou
adiado, com registro na auditoria. No servidor, use:

    scripts/deploy-safe.sh [--wait SEGUNDOS]

`--wait` aguarda os trabalhos terminarem antes de reiniciar.
Forçar só em emergência, com `ALPSYNC_DEPLOY_FORCE=1` (fica
auditado). Mudança só de tela (estático) não precisa reiniciar.
