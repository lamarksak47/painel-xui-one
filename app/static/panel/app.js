/* Painel XUI One — front-end (layout do protótipo sincronizador-de-vods) */
const $ = s => document.querySelector(s);
const main = $('#main');
let state = { view: 'conexao', m3u: null, target: 'local', items: [], cat: null, selected: new Set() };

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
  const t = await r.text();
  if (t.trimStart().startsWith('<')) { throw new Error('O painel não conseguiu falar com o banco XUI One. Tente de novo em alguns segundos.'); }
  let j; try { j = JSON.parse(t); } catch { j = { detail: t }; }
  if (!r.ok) {
    // Trava entre funções pesadas: outra função está rodando neste
    // painel. Mostra o aviso; OK repete o pedido com a confirmação,
    // Cancelar não inicia nada e o cliente fica onde está.
    if (j.detail && j.detail.code === 'heavy_running' && !opts._heavyConfirmed) {
      const ok = await heavyRunningModal(j.detail);
      if (!ok) {
        const err = new Error('Nada foi iniciado. Aguarde a função em andamento terminar e tente de novo.');
        err.cancelled = true;
        throw err;
      }
      let body = {};
      try { body = JSON.parse(opts.body || '{}'); } catch { body = {}; }
      return api(path, { ...opts, _heavyConfirmed: true, body: JSON.stringify({ ...body, confirm_heavy: true }) });
    }
    let msg = (j.detail && j.detail.message) || j.detail || ('Erro ' + r.status);
    if (r.status >= 500 || /internal server error/i.test(String(msg))) {
      msg = 'Algo deu errado no servidor ao fazer isso. Tente de novo em alguns segundos; se continuar, avise o suporte.';
    }
    const err = new Error(msg);
    err.detail = j.detail;
    err.status = r.status;
    throw err;
  }
  return j;
}
function heavyRunningModal(detail) {
  return new Promise(resolve => {
    const overlay = document.createElement('div');
    overlay.className = 'heavy-overlay';
    overlay.innerHTML = `<div class="heavy-modal" role="alertdialog" aria-modal="true">
      <h2>Já tem uma função em andamento</h2>
      <p>${esc(detail.message || 'Já tem uma função pesada em andamento neste painel. Não é ideal iniciar outra até ela terminar, porque pode sobrecarregar o seu servidor XUI. Quer continuar mesmo assim?')}</p>
      <div class="heavy-actions">
        <button class="btn secondary" data-heavy="cancel">Cancelar</button>
        <button class="btn" data-heavy="ok">OK, continuar mesmo assim</button>
      </div>
    </div>`;
    document.body.appendChild(overlay);
    const done = value => { overlay.remove(); resolve(value); };
    overlay.querySelector('[data-heavy="ok"]').onclick = () => done(true);
    overlay.querySelector('[data-heavy="cancel"]').onclick = () => done(false);
    overlay.addEventListener('click', e => { if (e.target === overlay) done(false); });
    overlay.querySelector('[data-heavy="cancel"]').focus();
  });
}
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c]));
const badge = (txt, cls) => `<span class="badge ${cls || ''}">${esc(txt)}</span>`;
const fmtDiff = d => d === 0 ? `<span class="diff-zero">0 · igual</span>` : d > 0 ? `<span class="diff-pos">+${d} · a mais</span>` : `<span class="diff-neg">${d} · a menos</span>`;

async function boot() {
  try {
    const me = await api('/api/auth/me');
    $('#me-label').textContent = 'Conectado como ' + me.username;
    if (me.panel && me.panel.expires_at) {
      const exp = new Date(me.panel.expires_at).toLocaleDateString('pt-BR');
      $('#me-label').textContent += ' · painel ' + me.panel.code + ' · vence em ' + exp;
    }
    $('#login-view').classList.add('hidden');
    $('#app-view').classList.remove('hidden');
    show('conexao');
    refreshNewsBadge();
  } catch {
    $('#login-view').classList.remove('hidden');
    $('#app-view').classList.add('hidden');
  }
}
$('#login-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#login-error').textContent = '';
  try {
    await api('/api/auth/login', { method: 'POST', body: JSON.stringify({ username: $('#login-user').value, password: $('#login-pass').value }) });
    boot();
  } catch (err) { $('#login-error').textContent = err.message; }
});
/* Recuperação da senha do painel: e-mail do dono -> código de 6
   dígitos por e-mail -> código + nova senha. Um formulário por vez
   no card: login ou recuperação, nunca os dois empilhados. */
function showLoginBox() {
  $('#recovery-box').classList.add('hidden');
  $('#login-box').classList.remove('hidden');
}
function showRecoveryBox() {
  $('#login-box').classList.add('hidden');
  $('#recovery-box').classList.remove('hidden');
  const resetVisible = !$('#recovery-reset-form').classList.contains('hidden');
  (resetVisible ? $('#recovery-code') : $('#recovery-email')).focus();
}
$('#forgot-link').addEventListener('click', showRecoveryBox);
$('#recovery-back').addEventListener('click', () => {
  showLoginBox();
  $('#login-user').focus();
});
$('#recovery-request-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#recovery-request-error').textContent = '';
  try {
    const r = await api('/api/auth/forgot-password', { method: 'POST', body: JSON.stringify({ email: $('#recovery-email').value }) });
    const ok = $('#recovery-request-ok');
    ok.textContent = r.message || 'Se o e-mail for o do dono deste painel, enviamos um código de 6 dígitos para ele.';
    ok.classList.remove('hidden');
    $('#recovery-request-form').classList.add('hidden');
    $('#recovery-reset-form').classList.remove('hidden');
    $('#recovery-code').focus();
  } catch (err) { $('#recovery-request-error').textContent = err.message; }
});
$('#recovery-reset-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#recovery-reset-error').textContent = '';
  if ($('#recovery-pass').value !== $('#recovery-pass2').value) {
    $('#recovery-reset-error').textContent = 'A confirmação da senha não confere.';
    return;
  }
  try {
    const r = await api('/api/auth/reset-password', { method: 'POST', body: JSON.stringify({ code: $('#recovery-code').value, password: $('#recovery-pass').value, password_confirm: $('#recovery-pass2').value }) });
    showLoginBox();
    $('#recovery-reset-form').classList.add('hidden');
    $('#recovery-request-form').classList.remove('hidden');
    $('#recovery-request-ok').classList.add('hidden');
    $('#recovery-email').value = '';
    $('#recovery-code').value = ''; $('#recovery-pass').value = ''; $('#recovery-pass2').value = '';
    $('#login-pass').value = '';
    const ok = $('#login-ok');
    ok.textContent = r.message || 'Senha do painel trocada. Entre com a nova senha.';
    ok.classList.remove('hidden');
    $('#login-user').focus();
  } catch (err) { $('#recovery-reset-error').textContent = err.message; }
});
$('#logout-btn').addEventListener('click', async () => { await api('/api/auth/logout', { method: 'POST' }); location.reload(); });
document.querySelectorAll('.nav-item').forEach(b => b.addEventListener('click', () => show(b.dataset.view)));

function show(view) {
  state.view = view;
  if (window._srvTimer) { clearInterval(window._srvTimer); window._srvTimer = null; }
  if (window._backupTimer) { clearInterval(window._backupTimer); window._backupTimer = null; }
  if (window._codeTimer) { clearInterval(window._codeTimer); window._codeTimer = null; }
  document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.view === view));
  // Indicador de carregamento imediato: a tela aparece na hora e os
  // dados preenchem em seguida, em vez de ficar parada na tela antiga
  // enquanto o servidor responde.
  main.innerHTML = '<div class="panel"><p class="sub">Carregando…</p></div>';
  ({ conexao: vConexao, servidores: vServidores, filmes: () => vSync('movie'), series: () => vSync('series'), canais: () => vSync('channel'), montar: vMontar, epg: vEpg, tmdb: vTmdb, links: vLinks, linkcheck: vLinkCheck, monitor: vMonitor, serveralerts: vServerAlerts, audience: vAudience, sourcequality: vSourceQuality, credenciais: vCredenciais, capas: vCapas, organizar: vOrganizar, organizecanais: vOrganizarCanais, movercanais: vMoverCanais, organizarbuques: vOrganizarBuques, jogos: vJogos, canaljogos: vCanalJogos, renomear: vRenomear, backup: vBackup, backuptelegram: vBackupTelegram, linhas: vLinhas, faxina: vFaxina, pedidos: vPedidos, log: vLog, relatorio: vRelatorio }[view])();
}

function stepsHtml(items) {
  return `<div class="steps"><ol>${items.map((s, i) => `<li><span class="n">${i + 1}</span><span>${s}</span></li>`).join('')}</ol></div>`;
}

function botStepsHtml(lastStep) {
  return `<div class="bot-steps"><p class="sub" style="margin:0 0 8px"><strong>Como ligar:</strong></p>${stepsHtml([
    'No Telegram, fale com o <strong>@BotFather</strong> e crie um bot com /newbot — ele devolve o token.',
    'Abra o bot e envie qualquer mensagem (ou adicione o bot no grupo/canal).',
    'Descubra o chat ID abrindo https://api.telegram.org/botSEU_TOKEN/getUpdates no navegador (procure "chat" com o "id") ou falando com o bot @getmyid_bot.',
    lastStep
  ])}</div>`;
}


/* Estado do acesso para gravar as capas na máquina do cliente:
   chave exclusiva do painel instalada pela conexão automática,
   senha SSH manual da tela Conexão, pendente (falta rodar o
   comando / chave removida lá) ou falta configurar. */
function coverAccessInfo(access) {
  const mode = (access || {}).mode || 'falta';
  const key = (access || {}).key || {};
  if (mode === 'automatica') return { mode, ok: true, pill: 'Capas: conectado pela conexão automática',
    text: `Acesso às capas <strong>conectado pela conexão automática</strong>: a chave exclusiva deste painel (${esc(key.comment || '')}) está instalada na sua máquina, então as capas são gravadas no seu servidor <strong>sem senha SSH</strong>. Para revogar, apague a linha <strong>${esc(key.comment || '')}</strong> do authorized_keys da sua máquina ou use o botão Revogar chave na tela Conexão.` };
  if (mode === 'manual') return { mode, ok: true, pill: 'Capas: SSH configurado',
    text: 'Acesso às capas pelo <strong>SSH manual antigo</strong> que já estava salvo neste painel. Ele continua funcionando até você rodar o comando de conexão automática uma vez na tela Conexão: aí a chave exclusiva deste painel assume e a senha antiga é apagada.' };
  if (mode === 'pendente') return { mode, ok: false, pill: 'Capas: falta rodar o comando',
    text: key.status === 'revoked'
      ? 'A chave de acesso às capas foi <strong>removida da sua máquina</strong> (ou recusada por ela), então a logo nas capas está pausada — a sincronia segue normal sem logo. Para voltar, gere um código na <strong>tela Conexão</strong> e rode o comando de conexão automática uma vez na sua máquina; sua conexão e suas configurações ficam como estão.'
      : 'Falta instalar o acesso às capas: gere um código na <strong>tela Conexão</strong> e rode o comando de conexão automática <strong>uma vez</strong> na sua máquina. Ele instala a chave exclusiva deste painel sem pedir senha SSH e sem perder sua conexão nem suas configurações. Até lá, a sincronia segue normal, sem aplicar a logo.' };
  return { mode, ok: false, pill: 'Capas: falta configurar',
    text: 'Falta o acesso para gravar as capas no seu servidor: rode o <strong>comando de conexão automática</strong> na tela Conexão (ele instala a chave exclusiva deste painel na sua máquina, sem pedir senha SSH). Até lá, a sincronia segue normal, sem aplicar a logo.' };
}

/* ---------------- Conexão ---------------- */
async function vConexao() {
  // Em paralelo: antes era um depois do outro, somando o tempo dos dois.
  const [st, conn] = await Promise.all([
    api('/api/status').catch(e => ({ error: e.message })),
    api('/api/connection').catch(() => ({}))
  ]);
  const seal = $('#seal-target'); if (seal) seal.textContent = st.target === 'xui' ? 'XUI One (MySQL)' : 'XUI One — conectar abaixo';
  const coverAccess = coverAccessInfo(conn.cover_access);
  const justConnected = !!window._justConnected;
  window._justConnected = false;
  main.innerHTML = `
  <div class="view-head"><span class="badge">Primeiro passo</span>
    <h1>Conectar na máquina do XUI One</h1>
    <p>Conecte de forma <strong>manual</strong>, informando o IP e os dados do banco, ou de forma <strong>automática</strong>, gerando um código para colar no SSH da máquina. Ao conectar, o painel lê os buquês, as categorias e os <strong>servidores</strong> do XUI One e libera Servidores, a Sincronia e as Ferramentas.</p></div>
  ${stepsHtml(['Conecte o painel ao banco do XUI One (manual ou automática).', 'Leia o link M3U em Filmes, Séries ou Canais e compare com o banco.', 'Sincronize só quando houver diferença de quantidade — o resto fica igual.'])}
  ${justConnected ? '<div class="msg show ok" style="margin-bottom:14px">✅ Conectado pela conexão automática. A tela já foi atualizada com a conexão nova, sem precisar recarregar a página.</div>' : ''}
  <div class="stats">
    <div class="stat"><div class="k">Canais no alvo</div><div class="v">${st.counts?.channel ?? '—'}</div><div class="s">ao vivo no banco</div></div>
    <div class="stat"><div class="k">Filmes no alvo</div><div class="v">${st.counts?.movie ?? '—'}</div><div class="s">VODs de filme</div></div>
    <div class="stat"><div class="k">Séries no alvo</div><div class="v">${st.counts?.series ?? '—'}</div><div class="s">séries no banco</div></div>
    <div class="stat"><div class="k">Episódios no alvo</div><div class="v">${st.counts?.episodes ?? '—'}</div><div class="s">episódios de séries</div></div>
  </div>
  <div class="conn-grid">
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><ellipse cx="12" cy="5" rx="8" ry="3"/><path d="M4 5v14c0 1.7 3.6 3 8 3s8-1.3 8-3V5"/><path d="M4 12c0 1.7 3.6 3 8 3s8-1.3 8-3"/></svg></span>
    <div><h2>Conexão manual</h2><p class="sub">IP da máquina do XUI One e dados do banco de dados (SQL)</p></div></div>
    <span class="pill ${st.connected ? 'ok' : ''}">${st.connected ? 'Conectado' : 'Não conectado'}</span></div>
  <p class="sub">O alvo atual é <b>${esc(st.target || '?')}</b> ${st.connected ? badge('conectado', 'ok') : badge('não conectado', 'warn')}</p>
  <div class="form-grid">
    <div class="field"><label>Host / IP</label><input id="c-host" type="text" value="${esc(conn.host || '')}" placeholder="ex.: 203.0.113.10"></div>
    <div class="field"><label>Porta</label><input id="c-port" type="number" value="${esc(conn.port || 3306)}"></div>
    <div class="field"><label>Banco</label><input id="c-db" type="text" value="${esc(conn.database || 'xui')}"></div>
    <div class="field"><label>Usuário</label><input id="c-user" type="text" value="${esc(conn.username || '')}"></div>
    <div class="field wide"><label>Senha do banco</label><input id="c-pass" type="password" placeholder="${conn.has_password ? '•••••• (já salva)' : ''}"></div>
  </div>
  <div class="actions"><button class="btn secondary" id="c-test">Testar conexão</button><button class="btn primary" id="c-save">Salvar e usar XUI One</button></div>
  <div class="msg" id="c-result"></div>
  ${st.error ? `<p class="note" style="color:var(--red)">${esc(st.error)}</p>` : '<p class="note">O painel conecta direto no banco real do XUI One. Configure a conexão manual ou automática.</p>'}</div>
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M9 17H7A5 5 0 0 1 7 7h2"/><path d="M15 7h2a5 5 0 1 1 0 10h-2"/><line x1="8" y1="12" x2="16" y2="12"/></svg></span>
    <div><h2>Conexão automática (código)</h2><p class="sub">O script cria um usuário e uma senha aleatórios, exclusivos dessa conexão, e instala a chave exclusiva deste painel para as capas</p></div></div>
    <span class="pill ${coverAccess.ok ? 'ok' : ''}">${esc(coverAccess.pill)}</span></div>
  <p class="sub">Gere um código, cole no SSH da máquina do XUI One e a conexão é feita direto. Válido por 10 minutos. Não precisa digitar usuário e senha do banco. O mesmo comando instala na sua máquina a <strong>chave exclusiva deste painel</strong>, que é o acesso usado para gravar as capas com a sua logo no seu servidor — sem pedir senha SSH em tela nenhuma. <strong>Já está conectado?</strong> Rode o comando de novo uma vez para ganhar esse acesso: sua conexão e suas configurações do painel ficam como estão, e rodar de novo não duplica nada.</p>
  <p class="sub">${coverAccess.text}</p>
  <div class="actions"><button class="btn secondary" id="code-gen">Gerar código</button></div>
  <div id="code-out" style="margin-top:12px"></div></div>
  </div>
  <div class="panel" style="margin-top:14px"><div class="panel-head"><div class="head-left">
    <div><h2>Acesso à sua máquina (capas e reinício)</h2><p class="sub">Sem campo de senha SSH: o acesso é só pela <strong>chave exclusiva deste painel</strong> (${esc(conn.panel_code || '')}), instalada pelo comando de conexão automática acima. É ela que grava as capas com a sua logo e reinicia servidores. Cada painel tem a sua chave, um não interfere no outro.${conn.legacy_ssh_manual ? ' Você ainda tem um <strong>SSH manual antigo</strong> salvo: ele continua valendo até rodar o comando de conexão automática uma vez; aí a senha antiga é apagada.' : ''}</p></div></div>
    <span class="pill ${coverAccess.ok ? 'ok' : ''}">${esc(coverAccess.pill)}</span></div>
  <p class="sub">${coverAccess.text}</p>
  <div class="actions">${(conn.cover_access || {}).key && conn.cover_access.key.status !== 'none' ? '<button class="btn secondary" id="key-revoke">Revogar chave</button>' : ''}</div>
  <div class="msg" id="s-result"></div>
  <p class="note">O reinício de servidor executa <b>service xuione restart</b> no servidor escolhido, só depois da sua confirmação, usando essa mesma chave (instalada na máquina principal).</p></div>
  <div class="panel" style="margin-top:14px"><div class="panel-head"><div class="head-left">
    <div><h2>Redefinir tudo</h2><p class="sub">Desconecta este painel do seu servidor e apaga <strong>toda a configuração do painel</strong>, como se você entrasse pela primeira vez.</p></div></div>
    <span class="pill ${(conn.reset || {}).remaining ? '' : 'ok'}">Restam ${(conn.reset || {}).remaining ?? 5} de ${(conn.reset || {}).limit ?? 5} redefinições</span></div>
  <p class="sub"><strong>Será apagado:</strong> a conexão com o seu XUI, as configurações de sincronia de filmes, séries e canais, as categorias mapeadas, as automáticas, o monitor e os alertas, a logo nas capas, os vínculos do Telegram e os registros do painel. Se der, a chave exclusiva instalada na sua máquina também é removida de lá.</p>
  <p class="sub"><strong>Não será apagado:</strong> sua conta, seu plano, o vencimento e o login deste painel. Nada é apagado no seu servidor — o painel só desconecta do nosso lado. Depois de redefinir, você conecta de novo como na primeira vez.</p>
  <p class="sub">Limite de <strong>${(conn.reset || {}).limit ?? 5} redefinições por painel</strong> (você já usou ${(conn.reset || {}).used ?? 0}). Para confirmar, digite <strong>REDEFINIR</strong> abaixo.</p>
  <div class="form-grid"><div class="field"><label>Digite REDEFINIR para confirmar</label><input id="reset-confirm" type="text" placeholder="REDEFINIR" autocomplete="off"></div></div>
  <div class="actions"><button class="btn danger" id="reset-all" ${(conn.reset || {}).remaining ? '' : 'disabled'}>Redefinir tudo</button></div>
  <div class="msg" id="reset-result"></div></div>`;
  const readForm = () => ({ host: $('#c-host').value, port: +$('#c-port').value || 3306, database: $('#c-db').value || 'xui', username: $('#c-user').value, password: $('#c-pass').value });
  const msgBox = $('#c-result');
  $('#c-test').onclick = async () => {
    msgBox.className = 'msg show'; msgBox.textContent = 'Testando…';
    try { const r = await api('/api/connection/test', { method: 'POST', body: JSON.stringify(readForm()) });
      msgBox.className = 'msg show ok';
      msgBox.innerHTML = `${badge('OK', 'ok')} ${r.bouquets} buquês (${esc(r.bouquet_names.join(', '))}) · ${r.servers} servidor(es) · ${r.live_clients} clientes conectados`;
    } catch (e) { msgBox.className = 'msg show err'; msgBox.textContent = e.message; }
  };
  $('#c-save').onclick = async () => {
    try { await api('/api/connection/save', { method: 'POST', body: JSON.stringify({ ...readForm(), target: 'xui' }) }); show('conexao'); }
    catch (e) { msgBox.className = 'msg show err'; msgBox.textContent = e.message; }
  };
  $('#code-gen').onclick = async () => {
    const genBtn = $('#code-gen');
    genBtn.disabled = true;
    let r;
    try { r = await api('/api/connection/code/generate', { method: 'POST' }); }
    catch (e) {
      genBtn.disabled = false;
      $('#code-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
      return;
    }
    // Aguardando conexão: a tela consulta o servidor a cada 4s e,
    // quando o comando rodar no SSH, atualiza sozinha (selo,
    // contadores, formulário e capas) sem refresh manual. Enquanto
    // espera, o formulário manual fica travado para ninguém salvar
    // dado antigo por cima da conexão nova que está chegando.
    let remaining = r.seconds_remaining ?? 600;
    const manualEls = ['#c-host', '#c-port', '#c-db', '#c-user', '#c-pass', '#c-test', '#c-save']
      .map(s => $(s)).filter(Boolean);
    manualEls.forEach(el => { el.disabled = true; });
    const fmtLeft = s => `${Math.floor(s / 60)}:${String(Math.max(0, s) % 60).padStart(2, '0')}`;
    const renderWaiting = () => {
      const out = $('#code-out'); if (!out) return;
      out.innerHTML = `<p>Código: <b style="font-size:20px;letter-spacing:2px">${esc(r.code)}</b></p>
      <p class="sub">No SSH da máquina do XUI One, rode (conecta o banco e instala a chave das capas, sem senha SSH):</p>
      <div class="code-box">${esc(r.command)}</div>
      <div class="msg show warn" style="display:flex;align-items:center;gap:10px;margin-top:12px"><span class="spinner" aria-hidden="true"></span><span><strong>Aguardando conexão…</strong> Rode o comando no SSH e volte aqui: esta tela mostra conectado sozinha, sem atualizar a página. O código vale por mais <strong id="code-left">${fmtLeft(remaining)}</strong>.</span></div>
      <p class="sub" style="margin-top:8px">Já conectado antes? Rodar de novo uma vez só acrescenta o acesso das capas, sem perder nada. O formulário manual fica travado enquanto aguarda, para não salvar dado antigo por cima da conexão nova.</p>`;
    };
    renderWaiting();
    if (window._codeTimer) clearInterval(window._codeTimer);
    let tick = 0;
    const stopWaiting = () => {
      if (window._codeTimer) { clearInterval(window._codeTimer); window._codeTimer = null; }
      manualEls.forEach(el => { el.disabled = false; });
      genBtn.disabled = false;
    };
    const expire = () => {
      stopWaiting();
      genBtn.textContent = 'Gerar outro código';
      const out = $('#code-out'); if (!out) return;
      out.innerHTML = `<div class="msg show err">⏰ O código expirou sem conexão. Gere outro código e rode o comando no SSH dentro do prazo de 10 minutos.</div>`;
    };
    window._codeTimer = setInterval(async () => {
      if (state.view !== 'conexao' || !$('#code-out')) { stopWaiting(); return; }
      tick += 1;
      remaining -= 1;
      const leftEl = $('#code-left');
      if (leftEl) leftEl.textContent = fmtLeft(remaining);
      if (remaining <= 0) { expire(); return; }
      if (tick % 4 !== 0) return; // consulta o servidor a cada 4s
      try {
        const s = await api('/api/connection/code/status?code=' + encodeURIComponent(r.code));
        if (typeof s.seconds_remaining === 'number' && s.state === 'waiting') remaining = s.seconds_remaining;
        if (s.state === 'connected') {
          stopWaiting();
          window._justConnected = true;
          show('conexao'); // recarrega selo, contadores e formulário novos
        } else if (s.state === 'expired' || s.state === 'unknown') {
          expire();
        }
      } catch (e) { /* falha passageira de rede: segue aguardando até expirar */ }
    }, 1000);
  };
  const revokeBtn = $('#key-revoke');
  if (revokeBtn) revokeBtn.onclick = async () => {
    if (!confirm('Revogar a chave exclusiva deste painel? A chave privada guardada aqui é apagada e as capas e o reinício de servidor param de funcionar até rodar o comando de conexão automática de novo. A conexão com o banco não é tocada.')) return;
    const box = $('#s-result');
    try {
      await api('/api/connection/ssh-key/revoke', { method: 'POST', body: '{}' });
      box.className = 'msg show ok'; box.textContent = 'Chave revogada neste painel.';
      show('conexao');
    } catch (e) { box.className = 'msg show err'; box.textContent = e.message; }
  };
  $('#reset-all').onclick = async () => {
    const box = $('#reset-result');
    if ($('#reset-confirm').value.trim().toUpperCase() !== 'REDEFINIR') {
      box.className = 'msg show err'; box.textContent = 'Digite REDEFINIR para confirmar.';
      return;
    }
    if (!confirm('Redefinir tudo mesmo? A conexão e todas as configurações deste painel serão apagadas (conta, plano, vencimento e login ficam). Isso não tem volta.')) return;
    box.className = 'msg show'; box.textContent = 'Redefinindo…';
    try {
      const r = await api('/api/connection/reset', { method: 'POST', body: JSON.stringify({ confirm: 'REDEFINIR' }) });
      box.className = 'msg show ok'; box.textContent = r.message;
      show('conexao');
    } catch (e) { box.className = 'msg show err'; box.textContent = e.message; }
  };
}

/* ---------------- Servidores ---------------- */
async function vServidores() {
  if (window._srvTimer) { clearInterval(window._srvTimer); window._srvTimer = null; }
  main.innerHTML = '<div class="card"><h3>Servidores</h3><p class="sub">Carregando leitura do XUI One…</p></div>';
  const fmtBytes = v => { if (v == null) return '—'; const u = ['B','KB','MB','GB','TB']; let i = 0, n = +v; while (n >= 1024 && i < u.length - 1) { n /= 1024; i++; } return n.toFixed(n >= 100 ? 0 : 1) + ' ' + u[i]; };
  const fmtKB = v => v == null ? '—' : fmtBytes(v * 1024);

  const askRestart = (id, name) => {
    const box = $('#srv-confirm'); if (!box) return;
    box.innerHTML = `<div class="panel" style="margin-top:14px"><h3>Reiniciar ${esc(name)}?</h3>
      <p>Tem certeza que deseja reiniciar o servidor <b>${esc(name)}</b>? Todos os clientes conectados nele vão cair.</p>
      <div class="actions"><button class="btn secondary" id="srv-cancel">Cancelar</button><button class="btn primary" id="srv-yes">Sim, reiniciar</button></div>
      <div id="srv-restart-out" style="margin-top:10px"></div></div>`;
    box.scrollIntoView({ behavior: 'smooth', block: 'center' });
    $('#srv-cancel').onclick = () => { box.innerHTML = ''; };
    $('#srv-yes').onclick = async () => {
      const out = $('#srv-restart-out');
      out.innerHTML = '<p class="sub">Reiniciando… aguarde.</p>';
      try {
        const r = await api('/api/servers/' + id + '/restart', { method: 'POST' });
        out.innerHTML = `<div class="msg show ok">Reinício de ${esc(r.server || name)} enviado. O servidor pode demorar alguns instantes para voltar.</div>`;
      } catch (e) { out.innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
  };

  const render = (s) => {
    const totalRunning = s.running_channels ?? (s.servers || []).reduce((a, x) => a + (x.running_streams || 0), 0);
    const cards = (s.servers || []).map(x => {
      const m = x.metrics || {};
      const cpu = m.cpu == null ? null : +m.cpu, ram = m.mem_used_percent == null ? null : +m.mem_used_percent;
      const offline = x.status != 1;
      return `<div class="server-card ${offline ? 'offline' : ''}">
      <div class="server-head"><div><div class="server-name">${esc(x.server_name)} ${x.is_main ? '<span class="tag info">principal</span>' : '<span class="tag same">proxy / LB</span>'}</div>
      <div class="server-host">${esc(x.server_ip || '')}</div></div>
      ${x.status == 1 ? badge('online', 'ok') : badge('offline', 'err')}</div>
      <div class="server-metrics">
        <div class="server-metric"><div class="k">Clientes</div><div class="v ${x.live_clients ? 'green' : ''}">${x.live_clients ?? '—'}</div></div>
        <div class="server-metric"><div class="k">Conexões</div><div class="v">${m.connections ?? '—'}</div></div>
        <div class="server-metric"><div class="k">Rodando</div><div class="v">${x.running_streams ?? m.running_streams ?? '—'}</div></div>
      </div>
      <div><div class="meter"><span>CPU</span><div class="meter-track"><div class="meter-fill ${cpu != null && cpu >= 80 ? 'danger' : cpu != null && cpu >= 60 ? 'warn' : ''}" style="width:${cpu == null ? 0 : Math.min(100, cpu)}%"></div></div><span class="val">${cpu == null ? '—' : cpu.toFixed(1) + '%'}</span></div>
      <div class="meter"><span>RAM</span><div class="meter-track"><div class="meter-fill ${ram != null && ram >= 80 ? 'danger' : ram != null && ram >= 60 ? 'warn' : ''}" style="width:${ram == null ? 0 : Math.min(100, ram)}%"></div></div><span class="val">${ram == null ? '—' : ram.toFixed(1) + '%'}</span></div></div>
      <div class="server-foot"><span>RAM <b>${fmtKB(m.mem_used)} / ${fmtKB(m.mem_total)}</b>${m.cpu_cores ? ` · ${m.cpu_cores} núcleos` : ''}</span>
      <span>Disco <b>${fmtBytes(m.disk_total)}</b></span>
      <span>Rede <b>↑ ${fmtBytes(m.bytes_sent)} · ↓ ${fmtBytes(m.bytes_received)}</b></span>
      <span>Uptime <b>${esc(m.uptime || '—')}</b></span></div>
      <div class="actions" style="margin-top:10px"><button class="btn secondary srv-restart" data-id="${x.id}" data-name="${esc(x.server_name)}">Reiniciar</button></div>
      </div>`;
    }).join('');
    const totalGeo = (s.geo || []).reduce((a, g) => a + g.count, 0);
    const geoBars = (s.geo || []).map(g => { const pct = totalGeo ? (g.count / totalGeo * 100) : 0; return `<div class="geo-row"><b>${esc(g.country)}</b><div class="bar" style="margin:0"><i style="width:${pct.toFixed(1)}%"></i></div><span>${g.count} · ${pct.toFixed(1)}%</span></div>`; }).join('');
    main.innerHTML = `
    <div class="view-head"><span class="badge">Leitura geral</span>
      <h1>Servidores</h1>
      <p>Leitura geral do XUI One: canais ao vivo, clientes conectados e canais rodando.</p>
      <div class="actions"><button class="btn secondary" id="srv-refresh">Atualizar</button><span class="sub" id="srv-updated"></span></div></div>
    <div class="card">
      <div class="stats">
        <div class="stat"><div class="k">Canais ao vivo</div><div class="v">${s.live_channels ?? '—'}</div><div class="s">canais no banco</div></div>
        <div class="stat"><div class="k">Clientes conectados</div><div class="v">${s.live_clients ?? 0}</div><div class="s">ao vivo agora</div></div>
        <div class="stat"><div class="k">Canais rodando</div><div class="v">${totalRunning}</div><div class="s">rodando nos servidores</div></div>
      </div>
      <div class="server-grid">${cards || '<p class="sub">Nenhum servidor lido — configure a conexão com o XUI One.</p>'}</div>
      <div id="srv-confirm"></div></div>
    <div class="card"><h3>De onde vêm as conexões</h3><p class="sub">Por país, a partir do GeoIP das conexões ao vivo${totalGeo ? ' · ' + totalGeo + ' conexões' : ''}.</p>
    ${geoBars || '<p class="sub">Sem conexões ao vivo no momento.</p>'}
    <div id="world-map"></div></div>`;
    const upd = $('#srv-updated'); if (upd) upd.textContent = 'Atualizado às ' + new Date().toLocaleTimeString('pt-BR');
    window._geo = s.geo || [];
    loadWorldMap();
    $('#srv-refresh').onclick = () => load(true);
    document.querySelectorAll('.srv-restart').forEach(b => b.addEventListener('click', () => askRestart(b.dataset.id, b.dataset.name)));
  };

  const load = async (manual) => {
    try {
      const s = await api('/api/servers');
      if (state.view === 'servidores') render(s);
    } catch (e) {
      if (state.view === 'servidores') main.innerHTML = `<div class="card"><h3>Servidores</h3><p style="color:var(--red)">${esc(e.message)}</p><div class="actions"><button class="btn secondary" id="srv-retry">Tentar de novo</button></div></div>`;
      const rt = $('#srv-retry'); if (rt) rt.onclick = () => load(true);
    }
  };

  await load(false);
  window._srvTimer = setInterval(() => {
    if (state.view !== 'servidores') return;
    const confirmBox = document.querySelector('#srv-confirm');
    if (confirmBox && confirmBox.innerHTML.trim()) return;
    load(false);
  }, 30000);
}

const COUNTRY_POS = {BR:[-14.2,-51.9],PT:[39.4,-8.0],US:[39.8,-98.6],CA:[56.1,-106.3],GB:[54.0,-2.0],IT:[41.9,12.5],ES:[40.2,-3.7],FR:[46.6,2.4],DE:[51.2,10.4],EC:[-1.8,-78.2],CR:[9.7,-83.7],ZA:[-30.6,22.9],EE:[58.6,25.0],CO:[4.6,-74.1],RO:[45.9,24.9],AR:[-38.4,-63.6],MX:[23.6,-102.5],CL:[-35.7,-71.5],PY:[-23.4,-58.4],UY:[-32.5,-55.8],BO:[-16.3,-63.6],PE:[-9.2,-75.0],VE:[6.4,-66.6],NL:[52.1,5.3],BE:[50.5,4.5],CH:[46.8,8.2],AT:[47.6,14.1],PL:[52.0,19.4],IE:[53.4,-8.2],SE:[62.0,15.0],NO:[64.5,11.5],DK:[56.3,9.5],JP:[36.2,138.3],AU:[-25.3,133.8],IN:[20.6,78.9]};
function loadWorldMap() {
  const el = document.getElementById('world-map'); if (!el || !window._geo || !window._geo.length) return;
  const init = () => {
    try {
      const map = L.map(el, { scrollWheelZoom: false }).setView([20, 0], 2);
      L.tileLayer('https://server.arcgisonline.com/ArcGIS/rest/services/Canvas/World_Dark_Gray_Base/MapServer/tile/{z}/{y}/{x}', { attribution: 'Esri &copy; OpenStreetMap', maxZoom: 6 }).addTo(map);
      const total = window._geo.reduce((a, g) => a + g.count, 0);
      window._geo.forEach(g => { const pos = COUNTRY_POS[g.country]; if (!pos) return; const pct = total ? (g.count / total * 100) : 0; L.circleMarker(pos, { radius: 6 + Math.sqrt(g.count) * 2, color: '#14b8a6', fillColor: '#14b8a6', fillOpacity: 0.7 }).addTo(map).bindPopup(`<b>${g.country}</b><br>${g.count} conexões · ${pct.toFixed(1)}%`); });
    } catch (e) { el.innerHTML = '<p class="sub">Mapa indisponível no momento.</p>'; }
  };
  if (window.L) { init(); return; }
  const link = document.createElement('link'); link.rel = 'stylesheet'; link.href = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.css'; document.head.appendChild(link);
  const sc = document.createElement('script'); sc.src = 'https://unpkg.com/leaflet@1.9.4/dist/leaflet.js'; sc.onload = init; sc.onerror = () => { el.innerHTML = '<p class="sub">Mapa indisponível no momento.</p>'; }; document.head.appendChild(sc);
}

/* ---------------- Sincronia: Filmes / Séries / Canais ---------------- */
function syncKindLabel(k) { return { movie: 'Filmes', series: 'Séries', channel: 'Canais' }[k]; }
function normCat(s) { return String(s || '').normalize('NFD').replace(/[\u0300-\u036f]/g, '').toLowerCase().replace(/[^a-z0-9 ]/g, ' ').replace(/\s+/g, ' ').trim(); }

/* Logo nas capas: configuração separada por tipo — a tela de
   Filmes só mostra/salva a dos filmes e a de Séries só a das
   séries (logo, canto, tamanho, fundo e liga/desliga próprios).
   Item novo já entra com a logo na capa; o Refazer aplica nos já
   cadastrados daquele tipo. */
function coverLogoHtml(kind) {
  if (kind === 'channel') return '';
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const Label = kind === 'movie' ? 'Filmes' : 'Séries';
  const other = kind === 'movie' ? 'Séries' : 'Filmes';
  return `<div class="panel" style="margin-top:14px" id="cl-panel"><h3>Logo nas capas de ${label}</h3>
    <p class="sub">Configuração só de <strong>${label}</strong> — a de ${other.toLowerCase()} fica na tela de sincronia de ${other}, sem interferir nesta. Envie a sua logo em <strong>PNG com fundo transparente</strong>, escolha o canto, o tamanho e o fundo, e confira na prévia. Com a função ligada, ${label} novos já entram na sincronia com a sua logo na capa. Para os que já estão cadastrados, use <strong>Refazer capas</strong> — roda em segundo plano, com progresso, e a capa original fica guardada para poder voltar. As capas geradas ficam <strong>no seu servidor</strong> (onde está o seu XUI), numa pasta que ele já serve — sem mexer na configuração dele. Como a conexão com o banco não grava arquivo, o acesso para gravar as capas vem do <strong>comando de conexão automática</strong> da tela Conexão, que instala a chave exclusiva deste painel na sua máquina: <strong>sem pedir senha SSH aqui</strong>. Quem já tinha SSH manual salvo continua até reconectar pela chave.</p>
    <div id="cl-warning"></div>
    <div class="cover-logo-grid">
      <div>
        <div class="cover-logo-row">
          <label class="select-all"><input type="checkbox" id="cl-enabled"> Ligado para ${Label}</label>
        </div>
        <div class="field" style="margin-top:12px"><label>Sua logo de ${label} (PNG transparente, até 2 MB)</label>
          <input id="cl-file" type="file" accept="image/png,.png">
          <p class="sub" id="cl-logo-status" style="margin-top:6px">Carregando…</p></div>
        <div class="field" style="margin-top:12px"><label>Domínio/IP do seu servidor (onde as capas de ${label} vão ficar)</label>
          <input id="cl-server-url" type="text" placeholder="Ex.: https://seuservidor.com ou http://123.45.67.89:8080">
          <p class="sub" style="margin-top:6px">É o endereço público do servidor do seu XUI. A capa passa a ser servida por ele, no seu domínio.</p></div>
        <div class="field" style="margin-top:12px"><label>Acesso para gravar as capas no seu servidor</label>
          <p class="sub" id="cl-access-status" style="margin-top:6px">Carregando…</p>
          <div class="actions" style="margin-top:8px"><button type="button" class="btn secondary" id="cl-test">Testar conexão e publicação</button></div>
          <div id="cl-test-out" style="margin-top:8px"></div>
          <p class="sub" style="margin-top:6px">O teste conecta na sua máquina com o acesso já configurado, grava uma capa de exemplo com a sua logo na pasta que o seu servidor já serve, confirma que ela abre pelo seu domínio e mostra o <strong>link direto da imagem de exemplo</strong> para você abrir e conferir — antes de aplicar em qualquer capa, sem trocar capa nenhuma e sem mexer na configuração do seu servidor.</p></div>
        <div class="cl-controls">
          <div class="cl-control-row">
            <div class="field cl-position-field"><label>Canto da capa</label>
              <select id="cl-position">
                <option value="top-left">Superior esquerdo</option>
                <option value="top-right">Superior direito</option>
                <option value="bottom-left">Inferior esquerdo</option>
                <option value="bottom-right">Inferior direito</option>
              </select></div>
            <div class="field cl-slider"><label>Tamanho da logo: <b id="cl-size-label">25%</b> da largura da capa</label>
              <input id="cl-size" type="range" min="5" max="60" step="1" value="25"></div>
          </div>
          <div class="cl-control-row">
            <div class="cl-bg-group">
              <label class="select-all"><input type="checkbox" id="cl-bg-enabled"> Fundo colorido atrás da logo</label>
              <div class="field cl-bg-color-field"><label>Cor do fundo</label>
                <input id="cl-bg-color" type="color" value="#000000"></div>
            </div>
            <div class="field cl-slider"><label>Força do fundo: <b id="cl-bg-opacity-label">85%</b></label>
              <input id="cl-bg-opacity" type="range" min="10" max="100" step="5" value="85"></div>
          </div>
        </div>
        <div class="actions" style="margin-top:14px">
          <button type="button" class="btn primary" id="cl-save">Salvar logo nas capas de ${label}</button>
          <button type="button" class="btn secondary" id="cl-redo">Refazer capas de ${label} já cadastrados</button>
          <button type="button" class="btn secondary" id="cl-restore">Voltar capas originais de ${label}</button>
          <button type="button" class="btn secondary hidden" id="cl-remove-logo">Remover logo de ${label}</button>
        </div>
        <p class="sub" id="cl-counts" style="margin-top:10px"></p>
        <div class="progress-wrap" id="cl-progress" style="margin-top:10px"><div class="progress-track"><div class="progress-fill" id="cl-fill" style="width:0%"></div></div>
        <div class="progress-meta" id="cl-meta"></div>
        <div class="actions" style="margin-top:8px"><button type="button" class="btn secondary hidden" id="cl-abort">Abortar</button></div></div>
        <div id="cl-out" style="margin-top:10px"></div>
      </div>
      <div class="cover-logo-preview">
        <img id="cl-preview" alt="Prévia da capa com a sua logo">
        <p class="sub">Prévia com capa de exemplo e a sua logo de verdade. A capa final sai em 600×900.</p>
      </div>
    </div></div>`;
}

async function initCoverLogo(kind) {
  if (kind === 'channel' || !$('#cl-panel')) return;
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const Label = kind === 'movie' ? 'Filmes' : 'Séries';
  const out = html => { const el = $('#cl-out'); if (el) el.innerHTML = html; };
  let previewUrl = null;
  let clTimer = null;
  const readControls = () => ({
    kind,
    enabled: $('#cl-enabled').checked,
    position: $('#cl-position').value,
    size_percent: Number($('#cl-size').value),
    bg_enabled: $('#cl-bg-enabled').checked,
    bg_color: $('#cl-bg-color').value,
    bg_opacity: Number($('#cl-bg-opacity').value),
    server_url: $('#cl-server-url').value.trim()
  });
  async function refreshPreview() {
    try {
      const r = await fetch('/api/sync/cover-logo/preview', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(readControls())
      });
      if (!r.ok) return;
      const blob = await r.blob();
      if (previewUrl) URL.revokeObjectURL(previewUrl);
      previewUrl = URL.createObjectURL(blob);
      const img = $('#cl-preview');
      if (img) img.src = previewUrl;
    } catch (e) { /* prévia é só visual; o salvar valida de verdade */ }
  }
  function applyStatus(st) {
    const c = st.config || {};
    $('#cl-enabled').checked = !!c.enabled;
    $('#cl-position').value = c.position || 'bottom-right';
    $('#cl-size').value = c.size_percent || 25;
    $('#cl-size-label').textContent = (c.size_percent || 25) + '%';
    $('#cl-bg-enabled').checked = !!c.bg_enabled;
    $('#cl-bg-color').value = c.bg_color || '#000000';
    $('#cl-bg-opacity').value = c.bg_opacity || 85;
    $('#cl-bg-opacity-label').textContent = (c.bg_opacity || 85) + '%';
    $('#cl-server-url').value = c.server_url || '';
    const access = coverAccessInfo(st.access);
    $('#cl-access-status').innerHTML = access.text;
    const warn = [];
    if (!access.ok) warn.push('o <strong>acesso para gravar as capas</strong> no seu servidor (veja abaixo)');
    if (!c.server_url) warn.push('o <strong>domínio/IP do seu servidor</strong> ainda não foi informado abaixo');
    $('#cl-warning').innerHTML = warn.length
      ? `<div class="msg show warn">Para a logo nas capas de ${label} funcionar, falta: ${warn.join(' e ')}. As capas ficam no seu servidor, então sem isso a sincronia segue normal, mas sem aplicar a logo.</div>`
      : '';
    $('#cl-logo-status').innerHTML = c.has_logo
      ? `Logo de ${label} enviada (${c.logo_width}×${c.logo_height}). Para trocar, escolha outro PNG — as capas novas de ${label} já usam a logo nova; use Refazer capas para atualizar as antigas.`
      : `Nenhuma logo de ${label} enviada ainda. Escolha o PNG transparente da sua marca.`;
    $('#cl-remove-logo').classList.toggle('hidden', !c.has_logo);
    const parts = [];
    if (st.applied) parts.push(`<b>${st.applied}</b> capa(s) de ${label} já com a sua logo`);
    if (st.pending) parts.push(`<b>${st.pending}</b> de ${label} na fila para aplicar`);
    $('#cl-counts').innerHTML = parts.join(' · ');
    refreshPreview();
    const job = st.latest_job;
    if (job && job.status === 'running') pollCoverLogo(job.id);
  }
  function renderJob(job) {
    const s = job.summary_parsed || JSON.parse(job.summary || '{}');
    const pw = $('#cl-progress');
    if (!pw) return;
    pw.classList.add('show');
    $('#cl-fill').style.width = (s.percent || 0) + '%';
    const phase = { preparando: 'Preparando', gerando: 'Gerando capas', restaurando: 'Voltando capas originais', concluido: 'Concluído', abortado: 'Abortado' }[s.phase] || 'Trabalhando';
    $('#cl-meta').innerHTML = `<span><b>${phase}</b></span>` +
      (s.total ? `<span><b>${s.processed || 0}</b> / ${s.total} (${s.percent || 0}%)</span>` : '') +
      (s.mode === 'restore'
        ? `<span><b>${s.restored || 0}</b> originais restauradas</span>`
        : `<span><b>${s.generated || 0}</b> personalizadas</span><span><b>${s.already || 0}</b> já estavam com a logo</span><span><b>${s.skipped || 0}</b> puladas</span><span><b>${s.failed || 0}</b> falhas</span>`);
    $('#cl-abort').classList.toggle('hidden', job.status !== 'running');
  }
  function pollCoverLogo(jobId) {
    if (clTimer) clearInterval(clTimer);
    $('#cl-abort').onclick = async () => {
      if (!confirm('Abortar o trabalho de logo nas capas? O que já foi feito fica como está.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); out('<p class="sub">Abortando…</p>'); }
      catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
    };
    let fails = 0;
    clTimer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderJob(job);
        if (['done', 'error', 'aborted'].includes(job.status)) {
          clearInterval(clTimer); clTimer = null;
          const s = JSON.parse(job.summary || '{}');
          out(job.status === 'done'
            ? `<div class="msg show ok">${esc((s.details || ['Trabalho concluído.'])[0])}</div>`
            : `<div class="msg show ${job.status === 'aborted' ? 'warn' : 'err'}">${esc((s.details || ['Trabalho interrompido.'])[0])}</div>`);
          try { applyStatus(await api('/api/sync/cover-logo?kind=' + kind)); } catch (e) { /* mantém a tela */ }
        }
      } catch (e) {
        if (++fails >= 5) { clearInterval(clTimer); clTimer = null; }
      }
    }, 2000);
  }
  ['cl-position', 'cl-bg-enabled', 'cl-bg-color'].forEach(id => {
    $('#' + id).addEventListener('change', refreshPreview);
  });
  $('#cl-size').addEventListener('input', () => {
    $('#cl-size-label').textContent = $('#cl-size').value + '%';
    refreshPreview();
  });
  $('#cl-bg-opacity').addEventListener('input', () => {
    $('#cl-bg-opacity-label').textContent = $('#cl-bg-opacity').value + '%';
    refreshPreview();
  });
  $('#cl-file').addEventListener('change', () => {
    const file = $('#cl-file').files[0];
    if (!file) return;
    if (file.size > 2 * 1024 * 1024) {
      out('<div class="msg show err">A logo passa de 2 MB. Envie um PNG menor.</div>');
      return;
    }
    const reader = new FileReader();
    reader.onload = async () => {
      out('<p class="sub">Enviando a logo…</p>');
      try {
        const st = await api('/api/sync/cover-logo/logo', {
          method: 'POST', body: JSON.stringify({ kind, data_base64: reader.result })
        });
        applyStatus(st);
        out(`<div class="msg show ok">Logo de ${label} enviada! Confira a prévia, ligue para ${Label} e clique em Salvar logo nas capas de ${label}.</div>`);
      } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
    };
    reader.readAsDataURL(file);
  });
  $('#cl-test').onclick = async () => {
    const box = $('#cl-test-out');
    // O teste não salva: o domínio digitado (ainda não salvo)
    // precisa continuar na tela depois, senão o campo esvazia
    // e parece que o erro foi falta de domínio.
    const typedUrl = $('#cl-server-url').value.trim();
    if (!typedUrl) {
      box.innerHTML = `<div class="msg show err">Informe o <strong>domínio/IP do seu servidor</strong> no campo acima antes de testar — é o endereço público onde as capas vão ficar (ex.: http://123.45.67.89:8080).</div>`;
      $('#cl-server-url').focus();
      return;
    }
    box.innerHTML = '<p class="sub">Testando a publicação no seu servidor…</p>';
    try {
      const r = await api('/api/sync/cover-logo/test', {
        method: 'POST',
        body: JSON.stringify({ ...readControls(), server_url: typedUrl })
      });
      box.innerHTML = `<div class="msg show ok">${esc(r.message)}<br><a href="${esc(r.example_url)}" target="_blank" rel="noopener"><strong>Ver a capa de exemplo com a sua logo</strong></a><br><span style="word-break:break-all">${esc(r.example_url)}</span></div>`;
      try { applyStatus(await api('/api/sync/cover-logo?kind=' + kind)); } catch (e) { /* mantém a tela */ }
      if (!$('#cl-server-url').value.trim()) $('#cl-server-url').value = typedUrl;
    } catch (e) {
      box.innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
      try { applyStatus(await api('/api/sync/cover-logo?kind=' + kind)); } catch (e2) { /* mantém a tela */ }
      if (!$('#cl-server-url').value.trim()) $('#cl-server-url').value = typedUrl;
    }
  };
  $('#cl-save').onclick = async () => {
    try {
      const st = await api('/api/sync/cover-logo/config', {
        method: 'POST', body: JSON.stringify(readControls())
      });
      applyStatus(st);
      const c = st.config;
      out(`<div class="msg show ok">Salvo! A logo nas capas de ${label} está ${c.enabled ? 'ligada' : 'desligada'}. ${Label} novos já entram com a logo na próxima sincronia.</div>`);
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#cl-remove-logo').onclick = async () => {
    if (!confirm(`Remover a logo de ${label} e desligar a função só para ${Label}? As capas já geradas continuam como estão.`)) return;
    try {
      applyStatus(await api('/api/sync/cover-logo/logo/remove', { method: 'POST', body: JSON.stringify({ kind }) }));
      out(`<div class="msg show ok">Logo de ${label} removida e função desligada para ${Label}.</div>`);
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  const startJob = async mode => {
    try {
      // Salva os ajustes da tela antes, para o trabalho usar
      // exatamente o que está na prévia.
      if (mode === 'redo') {
        await api('/api/sync/cover-logo/config', {
          method: 'POST', body: JSON.stringify(readControls())
        });
      }
      const r = await api('/api/sync/cover-logo/start', {
        method: 'POST', body: JSON.stringify({ kind, mode })
      });
      out(`<p class="sub">${mode === 'restore' ? 'Voltando as capas originais' : 'Refazendo as capas'} de ${label} em segundo plano — pode sair da tela e voltar, o progresso fica aqui.</p>`);
      pollCoverLogo(r.job_id);
    } catch (e) { if (!e.cancelled) out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#cl-redo').onclick = () => {
    if (!confirm(`Refazer as capas de todos os ${label} já cadastrados com a logo atual? Roda em segundo plano, com progresso, e a capa original de cada um fica guardada para poder voltar.`)) return;
    startJob('redo');
  };
  $('#cl-restore').onclick = () => {
    if (!confirm(`Voltar as capas originais de ${label}? Só volta quem teve a capa personalizada por aqui.`)) return;
    startJob('restore');
  };
  try {
    applyStatus(await api('/api/sync/cover-logo?kind=' + kind));
  } catch (e) {
    out(`<div class="msg show err">${esc(e.message)}</div>`);
  }
}

/* Top 10 automático: categoria especial com os mais populares
   do momento que já existem no catálogo, configurada separada
   por tipo — a tela de Filmes só liga/desliga o Top 10 Filmes e
   a de Séries só o Top 10 Séries. Atualiza ao fim de cada
   sincronia daquele tipo (manual e automática) e pelo botão
   Atualizar agora, em segundo plano. */
function top10Html(kind) {
  if (kind === 'channel') return '';
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const Label = kind === 'movie' ? 'Filmes' : 'Séries';
  const other = kind === 'movie' ? 'Séries' : 'Filmes';
  return `<div class="panel" style="margin-top:14px" id="t10-panel"><h3>Categoria automática Top 10 ${Label}</h3>
    <p class="sub">Configuração só de <strong>${label}</strong> — a de ${other.toLowerCase()} fica na tela de sincronia de ${other}, sem interferir nesta. Com a função ligada, o painel mantém no seu XUI a categoria <strong>“Top 10 ${Label}”</strong> com os 10 ${label} mais populares do momento (ranking de popularidade do TMDB) <strong>que já existem no seu catálogo</strong>, na ordem do ranking. Nada é duplicado: são os mesmos ${label}, que continuam também nas categorias originais deles. Conteúdo adulto não entra, e ${kind === 'movie' ? 'filme' : 'série'} sem identificação do TMDB também não — rode a Correção TMDB para identificar o catálogo. A categoria é atualizada sozinha ao fim de cada sincronia de ${label} (manual e automática), em segundo plano, sem travar a sincronia.</p>
    <p class="sub">Ao <strong>desligar</strong>, a categoria “Top 10 ${Label}” é <strong>esvaziada</strong> e fica vazia no XUI: nenhum ${kind === 'movie' ? 'filme' : 'série'} é apagado e a categoria original de cada um não muda. A categoria é gerenciada pelo painel — ${label} colocados nela à mão saem na próxima atualização.</p>
    <div class="cover-logo-row" style="margin-top:10px">
      <label class="select-all"><input type="checkbox" id="t10-enabled"> Ligado para ${Label} — manter a categoria “Top 10 ${Label}” atualizada</label>
    </div>
    <div class="actions" style="margin-top:12px">
      <button type="button" class="btn primary" id="t10-save">Salvar Top 10 de ${label}</button>
      <button type="button" class="btn secondary" id="t10-refresh">Atualizar agora</button>
    </div>
    <div id="t10-status" style="margin-top:10px"></div>
    <div id="t10-out" style="margin-top:10px"></div>
  </div>`;
}

async function initTop10(kind) {
  if (kind === 'channel' || !$('#t10-panel')) return;
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const out = html => { const el = $('#t10-out'); if (el) el.innerHTML = html; };
  let t10Timer = null;
  function applyStatus(st) {
    const c = st.config || {};
    $('#t10-enabled').checked = !!c.enabled;
    $('#t10-refresh').disabled = !c.enabled;
    const parts = [];
    if (c.enabled && c.last_items && c.last_items.length) {
      parts.push(`<p class="sub"><strong>Top 10 de ${label} agora</strong>${c.last_run ? ` (atualizado em ${esc(c.last_run)})` : ''}:</p>` +
        '<ol style="margin:6px 0 0 18px">' +
        c.last_items.map(it => `<li>${esc(it.name)}</li>`).join('') + '</ol>');
      if (c.order_supported === false) {
        parts.push('<p class="sub" style="margin-top:6px">Neste XUI a categoria existe, mas a ordem dos itens dentro dela é a padrão do servidor (não foi encontrada a coluna de ordem dos itens).</p>');
      }
    } else if (c.enabled) {
      parts.push(`<p class="sub">Ligado — a categoria “Top 10 ${kind === 'movie' ? 'Filmes' : 'Séries'}” é montada ao salvar, ao clicar em Atualizar agora e ao fim de cada sincronia de ${label}.</p>`);
    } else {
      parts.push('<p class="sub">Desligado — a categoria fica vazia e nada é atualizado.</p>');
    }
    if (c.last_error) {
      parts.push(`<div class="msg show warn" style="margin-top:8px">${esc(c.last_error)}</div>`);
    }
    $('#t10-status').innerHTML = parts.join('');
    const job = st.latest_job;
    if (job && job.status === 'running') pollTop10(job.id);
  }
  function pollTop10(jobId) {
    if (t10Timer) clearInterval(t10Timer);
    let fails = 0;
    t10Timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        if (['done', 'error', 'aborted'].includes(job.status)) {
          clearInterval(t10Timer); t10Timer = null;
          const s = JSON.parse(job.summary || '{}');
          out(`<div class="msg show ${job.status === 'done' ? 'ok' : (job.status === 'aborted' ? 'warn' : 'err')}">${esc((s.details || ['Trabalho concluído.'])[0])}</div>`);
          try { applyStatus(await api('/api/sync/top10?kind=' + kind)); } catch (e) { /* mantém a tela */ }
        }
      } catch (e) {
        if (++fails >= 5) { clearInterval(t10Timer); t10Timer = null; }
      }
    }, 2000);
  }
  $('#t10-save').onclick = async () => {
    const enabled = $('#t10-enabled').checked;
    try {
      const st = await api('/api/sync/top10/config', {
        method: 'POST', body: JSON.stringify({ kind, enabled })
      });
      applyStatus(st);
      out(`<p class="sub">Salvo! O Top 10 de ${label} está ${enabled ? 'ligado — montando a categoria em segundo plano…' : 'desligado — esvaziando a categoria em segundo plano…'}</p>`);
      if (st.job_id) pollTop10(st.job_id);
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#t10-refresh').onclick = async () => {
    try {
      const r = await api('/api/sync/top10/start', {
        method: 'POST', body: JSON.stringify({ kind })
      });
      out(`<p class="sub">Atualizando o Top 10 de ${label} em segundo plano — pode sair da tela e voltar.</p>`);
      pollTop10(r.job_id);
    } catch (e) { if (!e.cancelled) out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  try {
    applyStatus(await api('/api/sync/top10?kind=' + kind));
  } catch (e) {
    out(`<div class="msg show err">${esc(e.message)}</div>`);
  }
}

/* Banner e vídeo das novidades: material de divulgação gerado
   ao fim da sincronia daquele tipo (manual e automática) quando
   entra novidade, configurado separado por tipo — a tela de
   Filmes só liga/desliga o banner e o vídeo dos filmes e a de
   Séries só os das séries. A última geração fica visível no
   bloco, com baixar banner e baixar vídeo, e o histórico guarda
   as últimas gerações daquele tipo. */
function promoHtml(kind) {
  if (kind === 'channel') return '';
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const Label = kind === 'movie' ? 'Filmes' : 'Séries';
  const other = kind === 'movie' ? 'Séries' : 'Filmes';
  return `<div class="panel" style="margin-top:14px" id="promo-panel"><h3>Banner e vídeo das novidades de ${label}</h3>
    <p class="sub">Configuração só de <strong>${label}</strong> — a de ${other.toLowerCase()} fica na tela de sincronia de ${other}, sem interferir nesta. Com as opções ligadas, ao fim de cada sincronia de ${label} (manual e automática) que trouxer novidade, o painel gera em segundo plano um <strong>banner pronto para divulgar</strong> e/ou um <strong>vídeo curto de apresentação</strong> com as capas novas, o título e a data — com a sua logo daquele tipo, se houver logo configurada no bloco Logo nas capas. <strong>Sem novidade, nada é gerado.</strong> Conteúdo adulto fica fora do material. Quando entram muitos de uma vez, o banner e o vídeo mostram as <strong>12 primeiras novidades que entraram</strong> e a contagem total aparece no material. A geração não trava a sincronia, e o material fica aqui para você baixar e divulgar onde quiser. Ficam guardadas as <strong>últimas 5 gerações</strong> de ${label}; as mais antigas são apagadas.</p>
    <div class="cover-logo-row" style="margin-top:10px">
      <label class="select-all"><input type="checkbox" id="promo-banner"> Gerar banner das novidades de ${label}</label>
      <label class="select-all"><input type="checkbox" id="promo-video"> Gerar vídeo de apresentação das novidades de ${label}</label>
    </div>
    <div class="actions" style="margin-top:12px">
      <button type="button" class="btn primary" id="promo-save">Salvar banner e vídeo de ${label}</button>
    </div>
    <div id="promo-status" style="margin-top:10px"></div>
    <div id="promo-out" style="margin-top:10px"></div>
  </div>`;
}

async function initPromo(kind) {
  if (kind === 'channel' || !$('#promo-panel')) return;
  const label = kind === 'movie' ? 'filmes' : 'séries';
  const out = html => { const el = $('#promo-out'); if (el) el.innerHTML = html; };
  let promoTimer = null;
  const sizeText = bytes => {
    if (!bytes) return '';
    return bytes >= 1024 * 1024
      ? ` (${(bytes / 1024 / 1024).toFixed(1).replace('.', ',')} MB)`
      : ` (${Math.max(1, Math.round(bytes / 1024))} KB)`;
  };
  const phaseText = s => ({
    aguardando: 'aguardando a vez para gerar…',
    baixando_capas: 'baixando as capas das novidades…',
    gerando_banner: 'gerando o banner…',
    gerando_video: 'gerando o vídeo de apresentação…',
    concluido: 'concluindo…'
  }[s.phase] || 'gerando em segundo plano…');
  function historyHtml(st) {
    const hist = st.history || [];
    if (!hist.length) {
      return `<p class="sub">Nenhuma geração ainda — o banner e o vídeo aparecem aqui depois da primeira sincronia de ${label} com novidade, com as opções ligadas e salvas.</p>`;
    }
    const latest = hist[0];
    const parts = [];
    parts.push(`<p class="sub"><strong>Última geração</strong> — ${esc(latest.created_at)} · ${latest.new_count} novidade(s), ${latest.shown_count} capa(s) mostrada(s)${latest.warning ? ` · ${esc(latest.warning)}` : ''}</p>`);
    parts.push('<div class="promo-latest">');
    if (latest.banner) {
      parts.push(`<div class="promo-media"><img src="${esc(latest.banner.view_url)}" alt="Banner das novidades de ${label}"><div class="actions" style="margin-top:8px"><a class="btn primary" href="${esc(latest.banner.download_url)}" download>Baixar banner${sizeText(latest.banner.size)}</a></div></div>`);
    }
    if (latest.video) {
      parts.push(`<div class="promo-media"><video controls preload="metadata" src="${esc(latest.video.view_url)}"></video><div class="actions" style="margin-top:8px"><a class="btn primary" href="${esc(latest.video.download_url)}" download>Baixar vídeo${sizeText(latest.video.size)}</a></div></div>`);
    }
    parts.push('</div>');
    if (latest.titles && latest.titles.length) {
      parts.push(`<p class="sub" style="margin-top:8px">Capas mostradas: ${latest.titles.map(t => esc(t)).join(' · ')}</p>`);
    }
    if (hist.length > 1) {
      parts.push('<p class="sub" style="margin-top:12px"><strong>Gerações anteriores</strong> (ficam as últimas 5):</p>');
      parts.push('<div class="promo-history">' + hist.slice(1).map(h => {
        const links = [];
        if (h.banner) links.push(`<a href="${esc(h.banner.download_url)}" download>banner${sizeText(h.banner.size)}</a>`);
        if (h.video) links.push(`<a href="${esc(h.video.download_url)}" download>vídeo${sizeText(h.video.size)}</a>`);
        return `<div class="promo-history-row"><span>${esc(h.created_at)} · ${h.new_count} novidade(s)</span><span>${links.join(' · ')}</span></div>`;
      }).join('') + '</div>');
    }
    return parts.join('');
  }
  function applyStatus(st) {
    const c = st.config || {};
    $('#promo-banner').checked = !!c.banner_enabled;
    $('#promo-video').checked = !!c.video_enabled;
    const parts = [];
    const job = st.latest_job;
    if (job && job.status === 'running') {
      const s = job.summary_parsed || {};
      parts.push(`<div class="msg show warn">Gerando o material das novidades de ${label} em segundo plano — ${esc(phaseText(s))}${s.percent ? ` (${s.percent}%)` : ''} Pode sair da tela e voltar.</div>`);
      pollPromo();
    }
    if (c.last_error) {
      parts.push(`<div class="msg show warn" style="margin-top:8px">${esc(c.last_error)}</div>`);
    }
    parts.push(`<div style="margin-top:10px">${historyHtml(st)}</div>`);
    $('#promo-status').innerHTML = parts.join('');
  }
  function pollPromo() {
    if (promoTimer) return;
    let fails = 0;
    promoTimer = setInterval(async () => {
      try {
        const st = await api('/api/sync/promo?kind=' + kind);
        fails = 0;
        if (!st.latest_job || st.latest_job.status !== 'running') {
          clearInterval(promoTimer); promoTimer = null;
          const job = st.latest_job;
          const s = (job && job.summary_parsed) || {};
          if (job && (s.details || []).length) {
            out(`<div class="msg show ${job.status === 'done' ? 'ok' : (job.status === 'aborted' ? 'warn' : 'err')}">${esc(s.details[0])}</div>`);
          }
        }
        applyStatus(st);
      } catch (e) {
        if (++fails >= 5) { clearInterval(promoTimer); promoTimer = null; }
      }
    }, 2500);
  }
  $('#promo-save').onclick = async () => {
    try {
      const st = await api('/api/sync/promo/config', {
        method: 'POST',
        body: JSON.stringify({
          kind,
          banner_enabled: $('#promo-banner').checked,
          video_enabled: $('#promo-video').checked
        })
      });
      applyStatus(st);
      const c = st.config || {};
      out(`<p class="sub">Salvo! Banner de ${label} ${c.banner_enabled ? 'ligado' : 'desligado'}, vídeo de ${label} ${c.video_enabled ? 'ligado' : 'desligado'} — vale a partir da próxima sincronia de ${label} com novidade.</p>`);
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  try {
    applyStatus(await api('/api/sync/promo?kind=' + kind));
  } catch (e) {
    out(`<div class="msg show err">${esc(e.message)}</div>`);
  }
}

async function vSync(kind) {
  // Buquês + configuração salva em paralelo (antes era um depois do
  // outro, somando o tempo dos dois antes de mostrar a tela).
  const [bq, saved0, tg0] = await Promise.all([
    api('/api/bouquets').catch(() => ({ bouquets: [] })),
    api('/api/sync/config?kind=' + kind).catch(() => ({ config: null })),
    api('/api/telegram').catch(() => null)
  ]);
  const cfg0 = saved0.config || null;
  // Telegram: bot central do AlpSync; o liga/desliga é por tipo.
  const tgCfg = tg0 || { enabled: {}, central: null, destinations: null };
  let tgEnabled = { ...(tgCfg.enabled || {}) };
  state.sync = state.sync || {};
  const S = state.sync[kind] = { url: cfg0?.url || '', data: null, mappings: { ...(cfg0?.mappings || {}) }, selected: new Set(cfg0?.selected || []), bouquet: cfg0?.bouquet || '', source: cfg0?.source || 'm3u', adult: { ...(cfg0?.adult || {}) }, adultBouquet: cfg0?.adult_bouquet || '', xuiAdult: {}, mode: ['fresh', 'advanced'].includes(cfg0?.mode) ? cfg0.mode : 'update', advanced: { keep_old_link: !!(cfg0?.advanced && cfg0.advanced.keep_old_link), new_items: cfg0?.advanced && cfg0.advanced.new_items === 'auto' ? 'auto' : 'ask' }, categoryMode: ['platform', 'genre'].includes(cfg0?.category_mode) ? cfg0.category_mode : 'manual' };
  // Fontes em ordem de prioridade (Filmes/Séries): configuração
  // antiga de fonte única vira a Fonte 1, sem reconfigurar nada.
  S.sources = (Array.isArray(cfg0?.sources) && cfg0.sources.length)
    ? cfg0.sources.map(s => ({ url: s.url || '', source: s.source === 'api' ? 'api' : 'm3u' }))
    : [{ url: S.url, source: S.source }];
  S.url = S.sources[0].url; S.source = S.sources[0].source;
  const multiSource = kind !== 'channel';
  const adultBqs = (bq.bouquets || []).filter(x => /\+18/.test(x));
  if (!S.adultBouquet) S.adultBouquet = adultBqs.find(x => kind === 'movie' ? /filme/i.test(x) : /s[eé]rie/i.test(x)) || '';
  main.innerHTML = `
  <div class="view-head"><span class="badge">Passo 1 · ${multiSource ? 'Ler os links das fontes' : 'Ler o link'}</span>
    <h1>Sincronia — ${syncKindLabel(kind)}</h1>
    ${multiSource
      ? `<p>Cole o link da <strong>Fonte 1</strong> e, se quiser, adicione mais fontes em ordem de prioridade. Clique em <strong>Ler links</strong> para ver a prévia da mesclagem, escolha categoria por categoria para onde vai cada conteúdo no XUI One, o buquê e o modo, e clique em <strong>Iniciar sincronia</strong>. A configuração fica salva — quem usa uma fonte só continua igual.</p>`
      : `<p>Cole o link da lista M3U e clique em <strong>Ler link</strong>. Depois escolha, categoria por categoria, para onde vai cada conteúdo no XUI One, escolha o buquê e o modo da sincronia e clique em <strong>Iniciar sincronia</strong>. A configuração é feita uma só vez e fica salva — só precisa refazer se o link mudar.</p>`}</div>
  ${stepsHtml(multiSource
    ? ['Cole os links das fontes em ordem de prioridade e clique em Ler links.', 'Confira a prévia da mesclagem e marque as categorias, escolhendo em cada linha a categoria do XUI One.', 'Escolha o buquê e o modo da sincronia (atualização, do zero ou avançada).', 'Salve a configuração e clique em Iniciar sincronia.']
    : ['Cole o link M3U e clique em Ler link.', 'Marque as categorias e escolha, em cada linha, a categoria do XUI One para onde vai o conteúdo.', 'Escolha o buquê e o modo da sincronia (atualização, do zero ou avançada).', 'Salve a configuração e clique em Iniciar sincronia.'])}
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg></span>
    <div><h2>Passo 1 — ${multiSource ? 'Fontes em ordem de prioridade' : 'Ler o link M3U'}</h2><p class="sub">Somente por link, sem enviar arquivo</p></div></div>
    <span class="pill">${syncKindLabel(kind)}</span></div>
    ${multiSource ? `
    <div id="sync-sources"></div>
    <div class="actions" style="margin-top:10px"><button type="button" class="btn secondary" id="source-add">+ Adicionar fonte</button></div>
    <div class="merge-note">
      <p><strong>Como a mesclagem funciona:</strong> a <strong>Fonte 1 tem prioridade total</strong> e entra inteira. Cada fonte seguinte só adiciona o que ainda <strong>não existe nas anteriores</strong>, comparando pelo nome sem acento, sem diferença de maiúsculas e sem a marca de qualidade — o mesmo ${kind === 'movie' ? 'filme' : 'título'} em Full HD, 4K ou cinema conta como o mesmo item aqui, e fica a versão da fonte de maior prioridade. O ano, quando informado, diferencia títulos iguais.${kind === 'series' ? ' Em séries a comparação é episódio a episódio: episódio novo de série que já veio da Fonte 1 entra normalmente.' : ''}</p>
      <p>Em cada fonte você escolhe o método: baixar a lista M3U completa ou ir via API do provedor (mesmo link, item por item; em séries os episódios são buscados na hora da sincronia). Se uma fonte falhar ao ler ou sincronizar, o processo para com erro claro, <strong>nada é apagado</strong> e a lista antiga não é usada no lugar. A sincronia automática usa as mesmas fontes salvas.</p>
    </div>` : `
    <div class="field"><label>Link da lista M3U</label><input id="m3u-url" type="url" placeholder="https://exemplo.com/lista.m3u" value="${esc(S.url)}"></div>
    <div class="field"><label>Como quer sincronizar?</label>
      <div class="chips" id="sync-source">
        <button type="button" class="chip ${S.source === 'm3u' ? 'active' : ''}" data-source="m3u">Baixar a lista M3U completa</button>
        <button type="button" class="chip ${S.source === 'api' ? 'active' : ''}" data-source="api">Via API do provedor (item por item)</button>
      </div>
      <p class="sub" style="margin-top:6px">Via API, o painel usa o mesmo link (host, usuário e senha) e puxa os itens um por um pela API do provedor, sem baixar a lista inteira. Em séries, os episódios são buscados na hora da sincronia.</p></div>`}
    <div class="actions"><button class="btn primary" id="m3u-read">${multiSource ? 'Ler links' : 'Ler link'}</button>
    <button class="btn secondary" id="cfg-load">Carregar configuração salva</button></div>
    ${cfg0 ? `<p class="note" style="margin-top:10px">Configuração salva encontrada — ao ler ${multiSource ? 'os links' : 'o link'}, as categorias, o buquê e o mapeamento já vêm preenchidos.</p>` : `<p class="note" style="margin-top:10px">Ainda não há configuração salva para ${syncKindLabel(kind).toLowerCase()} — ela será criada na primeira sincronia.</p>`}
    <div id="m3u-out" style="margin-top:14px"></div></div>
  <div class="panel" style="margin-top:14px"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg></span>
    <div><h2>Passo 2 — Categorias e buquê</h2><p class="sub">Marque as categorias e, em cada linha, escolha a categoria do XUI One</p></div></div></div>
    ${kind !== 'channel' ? `<div class="panel" style="margin-bottom:14px" id="cat-mode-panel"><h3>Como categorizar ${kind === 'movie' ? 'os filmes' : 'as séries'}</h3>
      <p class="sub">Configuração só de <strong>${kind === 'movie' ? 'filmes' : 'séries'}</strong> — a de ${kind === 'movie' ? 'séries' : 'filmes'} fica na outra tela, sem interferir nesta. As categorias marcadas na tabela abaixo continuam definindo <strong>o que entra</strong> na sincronia; aqui você escolhe <strong>para qual categoria</strong> cada título vai.</p>
      <div class="chips" id="sync-category-mode" style="margin-top:10px">
        <button type="button" class="chip" data-cat-mode="manual">Padrão — mapeamento manual</button>
        <button type="button" class="chip" data-cat-mode="platform">Por plataforma</button>
        <button type="button" class="chip" data-cat-mode="genre">Por gênero</button>
      </div>
      <p class="sub" style="margin-top:8px" id="cat-mode-desc"></p>
      <div class="actions" style="margin-top:10px"><button type="button" class="btn secondary" id="cat-mode-preview">Ver prévia das categorias</button></div>
      <div id="cat-mode-out" style="margin-top:10px"></div></div>` : ''}
    <div id="map-wrap"><div class="empty">${multiSource ? 'Leia os links primeiro para ver as categorias da mesclagem.' : 'Leia o link primeiro para ver as categorias da lista.'}</div></div>
    <div class="field" style="margin-top:14px"><label>Buquê</label><select id="sync-bouquet">${bq.bouquets.map(x => `<option ${x === S.bouquet ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select></div>
    <div class="chips">${bq.bouquets.map(x => `<span class="chip"><b>${esc(x)}</b></span>`).join('')}</div>
    ${kind !== 'channel' && adultBqs.length ? `<div class="field" style="margin-top:14px"><label>Buquê para categorias adultas</label><select id="sync-adult-bouquet"><option value="">Mesmo buquê principal</option>${adultBqs.map(x => `<option ${x === S.adultBouquet ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select><p class="sub" style="margin-top:6px">Categorias marcadas como Adulto vão somente para este buquê; as demais vão para o buquê principal.</p></div>` : ''}
    <div class="panel" style="margin-top:14px"><h3>Notificação no Telegram</h3>
      <p class="sub">Quando a sincronia terminar com itens novos adicionados, o bot do AlpSync envia o resultado para o seu Telegram (privado, grupo ou canal). Sem adição nova, não envia nada (o log e o relatório registram tudo). Erro ou aborto sempre avisam. Você só recebe os avisos <strong>deste painel</strong>.</p>
      <label class="select-all"><input type="checkbox" id="tg-enabled" ${tgEnabled[kind] ? 'checked' : ''}> Enviar aviso no Telegram quando esta sincronia terminar</label>
      <p class="sub" id="tg-central-status" style="margin-top:10px">${tgCfg.central && tgCfg.central.configured ? `Bot do AlpSync: <strong>@${esc(tgCfg.central.username)}</strong> — conecte o seu Telegram abaixo.` : 'O bot do Telegram do AlpSync ainda não foi configurado pelo administrador. Assim que ele estiver ativo, o botão de conectar libera aqui. A sincronia continua normal, sem aviso.'}</p>
      <div id="tg-destinations" style="margin-top:10px"></div>
      <div class="actions" style="margin-top:10px">
        <button type="button" class="btn primary" id="tg-connect" ${tgCfg.central && tgCfg.central.configured ? '' : 'disabled'}>Conectar Telegram</button>
        <button type="button" class="btn secondary" id="tg-test-bot">Testar bot</button>
        <button type="button" class="btn secondary" id="tg-refresh">Atualizar destinos</button>
        <button type="button" class="btn secondary" id="tg-save-enabled">Salvar avisos</button>
      </div>
      <div id="tg-connect-out" style="margin-top:10px"></div>
      <div id="tg-out" style="margin-top:10px"></div></div>
    ${coverLogoHtml(kind)}
    ${top10Html(kind)}
    ${promoHtml(kind)}
    ${kind !== 'channel' ? `<div class="field" style="margin-top:14px"><label>Passo 3 — Modo da sincronia</label>
    <div class="chips" id="sync-mode">
      <button type="button" class="chip ${S.mode === 'update' ? 'active' : ''}" data-mode="update">Atualização — manter o que já existe</button>
      <button type="button" class="chip chip-danger ${S.mode === 'fresh' ? 'active' : ''}" data-mode="fresh">Do zero — apagar tudo e refazer</button>
      <button type="button" class="chip ${S.mode === 'advanced' ? 'active' : ''}" data-mode="advanced">Avançada — troca de fornecedor, só troca o link</button>
    </div>
    <p class="sub" style="margin-top:6px" id="sync-mode-desc"></p>
    <div id="advanced-opts" hidden>
      <label class="select-all"><input type="checkbox" id="adv-keep-old"> Manter o link antigo como reserva (o novo vira o principal)</label>
      <div class="field" style="margin-top:10px"><label>Item novo que o fornecedor adicionar</label>
      <div class="chips" id="adv-new-items">
        <button type="button" class="chip" data-adv-new="ask">Perguntar na prévia</button>
        <button type="button" class="chip" data-adv-new="auto">Entrar direto</button>
      </div></div>
      <div id="adv-preview-out" style="margin-top:12px"></div>
    </div></div>` : ''}
    <div class="actions" style="margin-top:14px"><button class="btn secondary" id="cfg-save">Salvar configuração</button>
    <button class="btn primary" id="sync-run" disabled>Iniciar sincronia</button></div>
    <p class="gate-note" id="gate-note" style="margin-top:12px">${multiSource ? 'Leia os links primeiro para liberar a sincronia.' : 'Leia o link primeiro para liberar a sincronia.'}</p>
    <div id="sync-out" style="margin-top:14px"></div>
    <div class="panel" style="margin-top:14px"><h3>Sincronia automática</h3>
      <p class="sub">O painel sincroniza sozinho, uma vez por dia, no horário que você escolher (horário de Brasília), usando a configuração salva desta tela.</p>
      <div class="form-grid"><label class="select-all"><input type="checkbox" id="auto-enabled"> Sincronia automática ligada</label>
      <div class="field"><label>Horário do dia</label><input id="auto-time" type="time" value="03:00"></div></div>
      <div class="actions" style="margin-top:10px"><button class="btn secondary" id="auto-save">Salvar horário da automática</button></div>
      <div id="auto-out" style="margin-top:10px"></div></div>
    <div class="progress-wrap" id="sync-progress"><div class="progress-track"><div class="progress-fill" id="sync-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="sync-meta"></div><div class="progress-time" id="sync-time"></div></div>
    <div class="panel" id="sync-log-panel" hidden style="margin-top:14px"><div class="panel-head"><div class="head-left"><div><h2>Log da sincronia</h2><p class="sub">Acompanhe ao vivo: o andamento geral e o que entrou de novo</p></div></div><button class="btn secondary" id="sync-abort">Abortar sincronia</button></div>
    <div class="sync-log-grid">
      <div class="sync-log-col"><h3>Log geral</h3><p class="sub">Nome do item e o que foi feito — inserido, atualizado ou pulado</p>
        <div class="sync-log-spacer" aria-hidden="true"></div>
        <div class="log-box" id="sync-log"><div class="log-line"><span class="log-msg">Aguardando itens…</span></div></div></div>
      <div class="sync-log-col"><h3>Adicionados e atualizados</h3><p class="sub">Só o que foi adicionado ou atualizado, no formato para compartilhar</p>
        <div class="actions" style="margin:0 0 10px"><button class="btn secondary" id="sync-copy">Copiar</button><span class="sub" id="sync-copy-out"></span></div>
        <pre class="added-text" id="sync-added-text">Nada adicionado ainda.</pre></div>
    </div></div></div>`;

  function updateModeUI() {
    // Modo da sincronia (só filmes/séries): atualiza os botões, a
    // descrição e o botão Iniciar. Sem a seção (canais), não faz nada.
    const desc = $('#sync-mode-desc');
    if (!desc) return;
    const label = kind === 'movie' ? 'filmes' : 'séries';
    document.querySelectorAll('#sync-mode .chip').forEach(x => x.classList.toggle('active', x.dataset.mode === S.mode));
    const run = $('#sync-run');
    const advOpts = $('#advanced-opts');
    if (advOpts) advOpts.hidden = S.mode !== 'advanced';
    if (S.mode === 'advanced') {
      desc.textContent = `Avançada (troca de fornecedor): casa a lista nova com os ${label} que já estão no seu banco e troca só o link — ID, nome, capa, categoria e buquê ficam os mesmos, então o aplicativo do cliente não quebra. Ao iniciar, ela mostra primeiro uma prévia em três grupos (casados, só na lista nova e só no banco) e nada é alterado até você confirmar. Item novo entra na categoria de mesmo nome ou, sem ela, na categoria do gênero; adulto novo sem casamento é descartado e o adulto que já está no banco fica como está. A sincronia automática nunca usa este modo.`;
      if (run) { run.textContent = 'Gerar prévia da avançada'; run.classList.remove('danger'); }
      const ko = $('#adv-keep-old'); if (ko) ko.checked = !!S.advanced.keep_old_link;
      document.querySelectorAll('#adv-new-items .chip').forEach(x => x.classList.toggle('active', x.dataset.advNew === S.advanced.new_items));
    } else if (S.mode === 'fresh') {
      desc.textContent = `Do zero: apaga TODOS os ${label} do XUI One e TODAS as categorias de ${label}, recria as categorias na ordem da lista e sincroniza tudo de novo. Não pode ser desfeito.`;
      if (run) { run.textContent = 'Iniciar sincronia do zero'; run.classList.add('danger'); }
    } else {
      desc.textContent = 'Atualização: só adiciona o que é novo e atualiza os links mudados — nada é apagado.';
      if (run) { run.textContent = 'Iniciar sincronia'; run.classList.remove('danger'); }
    }
  }

  function updateCategoryModeUI() {
    const desc = $('#cat-mode-desc');
    if (!desc) return;
    const label = kind === 'movie' ? 'filmes' : 'séries';
    const prefix = kind === 'movie' ? 'FILMES' : 'SÉRIES';
    document.querySelectorAll('#sync-category-mode .chip').forEach(x => x.classList.toggle('active', x.dataset.catMode === S.categoryMode));
    const previewBtn = $('#cat-mode-preview');
    if (previewBtn) previewBtn.disabled = S.categoryMode === 'manual';
    if (S.categoryMode === 'platform') {
      desc.innerHTML = `Por plataforma: na sincronia, a categoria principal de cada título vira <strong>${prefix} | NETFLIX</strong>, <strong>${prefix} | PRIME VIDEO</strong> etc., conforme a plataforma de streaming no Brasil informada pelo TMDB (assinatura, grátis ou com anúncios). Título sem plataforma informada no TMDB vai para <strong>${prefix} | SEM PLATAFORMA</strong>, sem chute.`;
    } else if (S.categoryMode === 'genre') {
      desc.innerHTML = `Por gênero: na sincronia, a categoria principal de cada título vira <strong>${prefix} | AÇÃO</strong>, <strong>${prefix} | DRAMA</strong> etc., conforme o primeiro gênero informado pelo TMDB. Título sem gênero informado no TMDB vai para <strong>${prefix} | SEM GÊNERO</strong>, sem chute.`;
    } else {
      desc.innerHTML = `Padrão: cada categoria da lista vai para a categoria do XUI One escolhida na tabela abaixo, como sempre foi. Nada muda para quem já usa o mapeamento manual.`;
      const out = $('#cat-mode-out'); if (out) out.innerHTML = '';
      return;
    }
    desc.innerHTML += ` <strong>Antes de sincronizar, entenda o efeito:</strong> trocar de modo <strong>não apaga nenhum ${kind === 'movie' ? 'filme' : 'série'} nem categoria antiga</strong> — na próxima sincronia (manual ou automática) os ${label} das categorias marcadas mudam de categoria principal, e as categorias antigas ficam no XUI, podendo ficar vazias, até você apagar se quiser. O mapeamento manual salvo fica guardado para voltar ao Padrão. <strong>Conteúdo adulto fica fora da automação</strong>: categoria marcada como Adulto continua indo para o destino manual da tabela e para o buquê adulto. O buquê escolhido continua valendo, e o Top 10, se ligado, continua como segunda categoria. Exige o <strong>TMDB ativo no seu XUI</strong> (a chave que a sincronia já usa para capa e sinopse): sem TMDB, a automação não é aplicada, a sincronia segue pelo mapeamento manual e o aviso fica no log e no relatório. Na primeira vez a identificação pode demorar (o progresso aparece na tela); depois o painel guarda o resultado e as próximas sincronias são rápidas. Salve a configuração para a automática usar o mesmo modo.`;
  }

  async function loadCategoryPreview() {
    const out = $('#cat-mode-out');
    if (!out || S.categoryMode === 'manual') return;
    out.innerHTML = '<p class="sub">Montando a prévia a partir do catálogo atual e do que já foi identificado…</p>';
    try {
      const r = await api('/api/sync/auto-category/preview', { method: 'POST', body: JSON.stringify({ kind, category_mode: S.categoryMode }) });
      const pv = r.preview || {};
      const label = kind === 'movie' ? 'filmes' : 'séries';
      let html = '';
      if (r.warning) html += `<div class="msg show warn">${esc(r.warning)}</div>`;
      if ((pv.categories || []).length) {
        html += `<p class="sub" style="margin-top:8px"><strong>Prévia:</strong> ${pv.categories_count} categoria(s) já dá para saber pelo catálogo atual:</p>` +
          '<div class="compare-grid" style="margin-top:6px"><span class="ch">Categoria</span><span class="ch">Itens</span>' +
          pv.categories.map(c => `<span>${esc(c.name)}</span><span class="num">${c.items}</span>`).join('') + '</div>';
      } else {
        html += `<p class="sub" style="margin-top:8px"><strong>Prévia:</strong> ainda não há título identificado para mostrar as categorias — elas são montadas na primeira sincronia neste modo e o resultado completo fica no log e no relatório.</p>`;
      }
      html += `<p class="sub" style="margin-top:6px">${pv.known_items || 0} ${label} já identificados · ${pv.unknown_items || 0} a identificar na sincronia · ${pv.adult_items || 0} adultos fora da automação. Sem ${S.categoryMode === 'platform' ? 'plataforma' : 'gênero'} no TMDB, o título vai para <strong>${esc(r.reserve_name)}</strong>. A prévia é do catálogo atual; a contagem final da lista sincronizada aparece no log e no relatório.</p>`;
      out.innerHTML = html;
    } catch (e) { if (!e.cancelled) out.innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }

  function readSourcesUI() {
    // Fontes como estão na tela, em ordem de prioridade. Canais
    // continuam com o campo único de sempre.
    if (!multiSource) {
      const url = ($('#m3u-url')?.value || '').trim();
      S.sources = [{ url, source: S.source }];
      S.url = url;
      return S.sources;
    }
    const rows = [...document.querySelectorAll('#sync-sources .sync-source-row')];
    if (rows.length) {
      S.sources = rows.map(r => ({
        url: r.querySelector('.src-url').value.trim(),
        source: r.dataset.method === 'api' ? 'api' : 'm3u'
      }));
    }
    if (!S.sources.length) S.sources = [{ url: '', source: 'm3u' }];
    S.url = S.sources[0].url; S.source = S.sources[0].source;
    return S.sources;
  }

  function renderSources() {
    if (!multiSource) return;
    const box = $('#sync-sources');
    if (!box) return;
    box.innerHTML = S.sources.map((s, i) => `
    <div class="builder-source sync-source-row" data-method="${s.source}">
      <span class="priority-badge">${i + 1}</span>
      <div class="sync-source-fields">
        <div class="field"><label>Fonte ${i + 1}${i === 0 ? ' — principal (prioridade total)' : ' — complemento (só adiciona o que falta)'}</label>
          <input class="src-url" ${i === 0 ? 'id="m3u-url"' : ''} type="url" placeholder="https://exemplo.com/lista.m3u" value="${esc(s.url)}"></div>
        <div class="chips src-methods">
          <button type="button" class="chip ${s.source === 'm3u' ? 'active' : ''}" data-method="m3u">Baixar a lista M3U completa</button>
          <button type="button" class="chip ${s.source === 'api' ? 'active' : ''}" data-method="api">Via API do provedor (item por item)</button>
        </div>
        <div class="actions sync-source-actions">
          <button type="button" class="btn secondary small" data-act="up" ${i === 0 ? 'disabled' : ''}>↑ Subir prioridade</button>
          <button type="button" class="btn secondary small" data-act="down" ${i === S.sources.length - 1 ? 'disabled' : ''}>↓ Descer</button>
          <button type="button" class="btn secondary small" data-act="remove" ${S.sources.length <= 1 ? 'disabled' : ''}>Remover fonte</button>
        </div>
      </div>
    </div>`).join('');
    const add = $('#source-add');
    if (add) add.disabled = S.sources.length >= 10;
  }

  function sourcesSignature() {
    return JSON.stringify(readSourcesUI().filter(s => s.url));
  }

  function markSourcesChanged() {
    // Fonte mexida depois da leitura: a prévia e as categorias da
    // tela são das fontes antigas. Trava o Iniciar até ler de novo,
    // para nunca sincronizar com mapeamento de outra mesclagem.
    if (!S.readSignature) return;
    const run = $('#sync-run'), gn = $('#gate-note');
    if (!run || !gn) return;
    if (sourcesSignature() !== S.readSignature) {
      run.disabled = true;
      gn.className = 'gate-note equal';
      gn.textContent = multiSource
        ? 'As fontes mudaram depois da leitura — clique em Ler links para atualizar a prévia da mesclagem e as categorias antes de sincronizar.'
        : 'O link mudou depois da leitura — clique em Ler link para atualizar a prévia e as categorias antes de sincronizar.';
    } else if (S.gateDiff) {
      run.disabled = false;
      gn.className = 'gate-note ready';
      gn.textContent = 'Sincronia liberada — confira o mapeamento, salve a configuração e clique em Iniciar sincronia.';
    } else {
      run.disabled = true;
      gn.className = 'gate-note equal';
      gn.textContent = 'Sem diferença — nada será alterado.';
    }
  }

  function sourcesPreviewHtml(r) {
    // Prévia da mesclagem: contagens por fonte e total mesclado,
    // antes de sincronizar. Só host e método — nunca o link.
    const stats = r.sources_preview || [];
    if (!multiSource || !stats.length) return '';
    const total = r.merge_total || {};
    const methodLabel = m => m === 'api' ? 'API' : 'M3U';
    let head, rows, totalRow;
    if (kind === 'series') {
      head = '<span class="ch">Fonte</span><span class="ch">Séries na fonte</span><span class="ch">Episódios na fonte</span><span class="ch">Séries novas na mesclagem</span><span class="ch">Episódios que entram</span><span class="ch">Repetidos ignorados</span>';
      rows = stats.map(s => `<span>Fonte ${s.index} (${methodLabel(s.method)}${s.host ? ' · ' + esc(s.host) : ''})</span><span class="num">${s.titles}</span><span class="num">${s.episodes_pending ? 'na sincronia' : s.episodes}</span><span class="num">${s.new_titles}</span><span class="num">${s.episodes_pending ? '—' : (s.kept_episodes ?? s.kept_items)}</span><span class="num">${s.duplicates_skipped}</span>`).join('');
      const pending = stats.some(s => s.episodes_pending);
      totalRow = `<span><b>Total mesclado</b></span><span class="num"><b>${total.titles ?? ''}</b></span><span class="num"><b>${pending ? 'na sincronia' : (total.episodes ?? '')}</b></span><span class="num"><b>${total.titles ?? ''}</b></span><span class="num"><b>${pending ? '—' : (total.items ?? '')}</b></span><span class="num"><b>${total.duplicates_skipped ?? 0}</b></span>`;
    } else {
      head = '<span class="ch">Fonte</span><span class="ch">Filmes na fonte</span><span class="ch">Entram na mesclagem</span><span class="ch">Repetidos ignorados</span>';
      rows = stats.map(s => `<span>Fonte ${s.index} (${methodLabel(s.method)}${s.host ? ' · ' + esc(s.host) : ''})</span><span class="num">${s.items}</span><span class="num">${s.kept_items}</span><span class="num">${s.duplicates_skipped}</span>`).join('');
      totalRow = `<span><b>Total mesclado</b></span><span class="num"><b>${total.titles ?? ''} títulos</b></span><span class="num"><b>${total.items ?? ''}</b></span><span class="num"><b>${total.duplicates_skipped ?? 0}</b></span>`;
    }
    return `<h3 style="margin-top:14px">Prévia da mesclagem de fontes</h3>
      <div class="compare-grid sources-grid sources-grid-${kind}">${head}${rows}${totalRow}</div>
      <p class="sub" style="margin-top:6px">Repetido é o título que já existe numa fonte de maior prioridade (nome sem acento, caixa ou qualidade) — fica a versão da fonte anterior.</p>`;
  }

  function readMappingUI() {
    const mappings = {}, selected = [], adult = {};
    document.querySelectorAll('#map-wrap tbody tr').forEach(tr => {
      const cat = tr.dataset.cat;
      if (tr.querySelector('.map-check').checked) selected.push(cat);
      const v = tr.querySelector('.map-select').value;
      mappings[cat] = v || null; // vazio = criar nova com o mesmo nome
      // Adulto: marcado na linha OU a categoria de destino já é adulta no XUI.
      const chk = tr.querySelector('.map-adult');
      adult[cat] = !!((chk && chk.checked) || (v && S.xuiAdult[normCat(v)]));
    });
    S.mappings = mappings; S.selected = new Set(selected); S.adult = adult;
    return { mappings, selected, adult };
  }

  function renderMapping(r) {
    const cats = (r.category_counts || []).filter(c => c.kind === kind);
    const xui = r.xui_categories || [];
    const byNorm = {};
    const xuiAdult = {};
    xui.forEach(c => { byNorm[normCat(c.name)] = c.name; if (c.is_adult) xuiAdult[normCat(c.name)] = true; });
    S.xuiAdult = xuiAdult;
    if (!cats.length) { $('#map-wrap').innerHTML = '<div class="empty">Nenhuma categoria desse tipo na lista.</div>'; return; }
    const saved = r.saved_config;
    if (saved) { S.mappings = { ...(saved.mappings || {}) }; S.selected = new Set(saved.selected || []); S.bouquet = saved.bouquet || S.bouquet; S.adult = { ...(saved.adult || {}) }; if (saved.adult_bouquet !== undefined) S.adultBouquet = saved.adult_bouquet; if (saved.mode) S.mode = ['fresh', 'advanced'].includes(saved.mode) ? saved.mode : 'update'; if (saved.advanced) S.advanced = { keep_old_link: !!saved.advanced.keep_old_link, new_items: saved.advanced.new_items === 'auto' ? 'auto' : 'ask' }; if (saved.category_mode) S.categoryMode = ['platform', 'genre'].includes(saved.category_mode) ? saved.category_mode : 'manual'; }
    updateModeUI();
    updateCategoryModeUI();
    if (saved && saved.bouquet) $('#sync-bouquet').value = saved.bouquet;
    const abSel = $('#sync-adult-bouquet');
    if (abSel && saved && saved.adult_bouquet !== undefined) abSel.value = saved.adult_bouquet || '';
    else if (abSel && S.adultBouquet) abSel.value = S.adultBouquet;
    const rows = cats.map(c => {
      const auto = byNorm[normCat(c.name)];
      const cur = S.mappings[c.name];
      const selVal = cur !== undefined ? (cur || '') : (auto || '');
      const checked = saved ? S.selected.has(c.name) : true;
      const opts = `<option value="">Criar nova com o mesmo nome</option>` + xui.map(x => `<option value="${esc(x.name)}" ${x.name === selVal ? 'selected' : ''}>${esc(x.name)}</option>`).join('');
      const tag = auto ? `<span class="pill ok">mesmo nome — reaproveita</span>` : `<span class="pill">nova</span>`;
      const isAdult = !!(S.adult[c.name] || (selVal && xuiAdult[normCat(selVal)]));
      return `<tr data-cat="${esc(c.name)}"><td><input type="checkbox" class="map-check" ${checked ? 'checked' : ''}></td>
        <td><b>${esc(c.name)}</b><br><span class="sub">${c.count} ${c.count === 1 ? 'item' : 'itens'}</span></td>
        <td><select class="map-select">${opts}</select></td><td>${tag}</td>
        <td class="adult-cell"><input type="checkbox" class="map-adult" title="Conteúdo adulto (+18)" ${isAdult ? 'checked' : ''}></td></tr>`;
    }).join('');
    $('#map-wrap').innerHTML = `
      <p class="sub">Categorias da lista à esquerda, categoria do XUI One à direita. Se o nome for igual, já vem selecionada e <b>não é criada outra</b>. Desmarque a caixinha para não sincronizar aquela categoria. Marque <b>Adulto</b> nas categorias de conteúdo adulto — a categoria é criada no XUI já marcada como adulta e o conteúdo vai para o buquê adulto.</p>
      <div class="actions" style="margin-bottom:10px"><button class="btn secondary small" id="map-all">Marcar todas</button>
      <button class="btn secondary small" id="map-none">Desmarcar todas</button></div>
      <table class="map-table"><thead><tr><th></th><th>Categoria da lista</th><th>Vai para (categoria no XUI One)</th><th></th><th>Adulto</th></tr></thead><tbody>${rows}</tbody></table>
      ${saved ? '<p class="note" style="margin-top:10px">Configuração salva carregada — buquê e mapeamento já preenchidos.</p>' : ''}`;
    $('#map-all').onclick = () => document.querySelectorAll('.map-check').forEach(c => c.checked = true);
    $('#map-none').onclick = () => document.querySelectorAll('.map-check').forEach(c => c.checked = false);
    // Ao trocar a categoria de destino, se ela já for adulta no XUI a
    // caixinha Adulto marca sozinha; senão, volta para o que estava salvo.
    $('#map-wrap').addEventListener('change', e => {
      if (!e.target.classList.contains('map-select')) return;
      const tr = e.target.closest('tr');
      const chk = tr && tr.querySelector('.map-adult');
      if (chk) chk.checked = !!(xuiAdult[normCat(e.target.value)] || S.adult[tr.dataset.cat]);
    });
  }

  function renderCompare(r) {
    const c = r.counts, t = r.target_counts;
    // Cada tela mostra SÓ o seu tipo: Filmes só filmes, Séries só séries,
    // Canais só canais.
    const rows = kind === 'movie' ? [['Filmes', c.movies, t.movie]]
      : kind === 'series' ? [['Séries', c.series, t.series], ['Episódios', c.episodes, t.episodes]]
      : [['Canais', c.channels, t.channel]];
    const key = { movie: 'movies', series: 'series', channel: 'channels' }[kind];
    const targetKey = { movie: 'movie', series: 'series', channel: 'channel' }[kind];
    const diff = c[key] !== t[targetKey];
    return `<div class="compare"><h3>Comparação — ${multiSource ? 'mesclagem' : 'lista'} × banco</h3>
      <div class="compare-grid"><span class="ch">Conteúdo</span><span class="ch">${multiSource ? 'Na mesclagem' : 'Na lista'}</span><span class="ch">No banco</span><span class="ch">Diferença</span>
      ${rows.map(([name, a, b]) => `<span>${name}</span><span class="num">${a}</span><span class="num">${b}</span><span>${fmtDiff(a - b)}</span>`).join('')}
      </div>
      ${sourcesPreviewHtml(r)}
      <div class="verdict ${diff ? 'diff' : 'equal'}">${diff
        ? `Há diferença em ${syncKindLabel(kind).toLowerCase()} (${c[key]} ${multiSource ? 'na mesclagem' : 'na lista'} × ${t[targetKey]} no banco) — a sincronia está liberada.`
        : `Sem diferença de quantidade em ${syncKindLabel(kind).toLowerCase()} (${c[key]} = ${t[targetKey]}) — a sincronia fica bloqueada e nada é alterado.`}</div></div>`;
  }

  function applyReadResult(r) {
    renderMapping(r);
    $('#m3u-out').innerHTML = renderCompare(r);
    const c = r.counts, t = r.target_counts;
    const key = { movie: 'movies', series: 'series', channel: 'channels' }[kind];
    const targetKey = { movie: 'movie', series: 'series', channel: 'channel' }[kind];
    const diff = c[key] !== t[targetKey];
    const gn = $('#gate-note');
    // Assinatura das fontes desta leitura: mexer numa fonte depois
    // trava o Iniciar até ler de novo (prévia velha não sincroniza).
    S.gateDiff = diff && !r.sources_stale;
    S.readSignature = r.sources_stale ? null : sourcesSignature();
    if (r.sources_stale) {
      // Fontes salvas mudaram desde a última leitura: a prévia
      // guardada não é das fontes atuais.
      $('#sync-run').disabled = true;
      gn.className = 'gate-note equal';
      gn.textContent = 'As fontes salvas mudaram desde a última leitura — clique em Ler links para atualizar a prévia e as categorias antes de sincronizar.';
    } else {
      $('#sync-run').disabled = !diff;
      gn.className = 'gate-note ' + (diff ? 'ready' : 'equal');
      gn.textContent = diff ? 'Sincronia liberada — confira o mapeamento, salve a configuração e clique em Iniciar sincronia.' : 'Sem diferença — nada será alterado.';
    }
    if (r.saved_config) { $('#sync-bouquet').value = r.saved_config.bouquet || $('#sync-bouquet').value; const abSel4 = $('#sync-adult-bouquet'); if (abSel4 && r.saved_config.adult_bouquet !== undefined) abSel4.value = r.saved_config.adult_bouquet || ''; }
  }

  let currentAddedText = '';
  function epsLabel(n) { return n === 1 ? '1 ep' : n + ' eps'; }
  function groupSeries(entries) {
    const groups = {};
    (entries || []).forEach(e => { (groups[e.category || 'Sem categoria'] = groups[e.category || 'Sem categoria'] || []).push(e); });
    return Object.keys(groups).sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()))
      .map(cat => [cat, groups[cat].slice().sort((a, b) => (a.name || '').toLowerCase().localeCompare((b.name || '').toLowerCase()))]);
  }
  function fmtJobDate(job) {
    const d = new Date((job && (job.finished_at || job.started_at)) || Date.now());
    return d.toLocaleDateString('pt-BR', { timeZone: 'America/Sao_Paulo' });
  }
  function buildAddedText(k, s, job) {
    const date = fmtJobDate(job || {});
    if (k === 'series') {
      const lines = [`🔥 ATUALIZAÇÃO de series ${date} 🔥`, ''];
      const novas = groupSeries(s.series_added || []);
      const atus = groupSeries(s.series_updated || []);
      if (novas.length) {
        lines.push('✅ SÉRIES NOVAS');
        novas.forEach(([cat, items]) => { lines.push(cat); items.forEach(e => lines.push(`› ${e.name} (${epsLabel(e.episodes || 0)})`)); });
        lines.push('');
      }
      if (atus.length) {
        lines.push('🔄 SÉRIES ATUALIZADAS');
        atus.forEach(([cat, items]) => { lines.push(cat); items.forEach(e => lines.push(`› ${e.name} (${epsLabel(e.episodes || 0)})`)); });
        lines.push('');
      }
      if (!novas.length && !atus.length) lines.push('Nenhuma série nova ou atualizada nesta sincronia.');
      if (s.series_overflow) lines.push(`(+ ${s.series_overflow} outras não listadas)`);
      return lines.join('\n').replace(/\n+$/, '') + '\n';
    }
    const label = k === 'channel' ? 'CANAIS' : 'FILMES';
    const lines = [`📊 SINCRONIZAÇÃO DE ${label} CONCLUÍDA`, date, `✅ Resumo: ${s.inserted || 0} novas adições`, ''];
    const byCat = s.added_by_cat || {};
    const counts = s.added_counts || {};
    const cats = [...new Set([...Object.keys(byCat), ...Object.keys(counts)])].sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase()));
    if (!cats.length) lines.push('Nenhum item adicionado nesta sincronia.');
    cats.forEach(cat => {
      const n = counts[cat] !== undefined ? counts[cat] : (byCat[cat] || []).length;
      lines.push(`${cat} (${n})`);
      (byCat[cat] || []).slice().sort((a, b) => a.toLowerCase().localeCompare(b.toLowerCase())).forEach(name => lines.push(`  • ${name}`));
    });
    if (s.added_overflow) lines.push(`  • ... e mais ${s.added_overflow} itens não listados`);
    return lines.join('\n').replace(/\n+$/, '') + '\n';
  }
  function renderAdded(job, s) {
    const el = $('#sync-added-text');
    if (!el) return;
    currentAddedText = buildAddedText(kind, s, job);
    el.textContent = currentAddedText;
  }

  function renderJobResult(job, s, jobId) {
    if (job.status === 'done') {
      return `<div class="compare"><h3>Resultado da sincronia</h3>
        <div class="totals" style="margin-bottom:0">
          <div class="total"><div class="num green">${s.inserted || 0}</div><div class="lbl">inseridos</div></div>
          <div class="total"><div class="num amber">${s.updated || 0}</div><div class="lbl">atualizados</div></div>
          <div class="total"><div class="num gray">${s.skipped || 0}</div><div class="lbl">pulados</div></div>
          <div class="total"><div class="num blue">${s.categories_reused || 0}</div><div class="lbl">categorias reaproveitadas</div></div>
          <div class="total"><div class="num">${s.categories_created || 0}</div><div class="lbl">categorias criadas</div></div>
        </div>
        ${kind === 'series' && s.series_total ? `<p class="sub" style="margin-top:10px">${s.series_new_count || 0} séries novas · ${s.series_updated_count || 0} atualizadas · ${s.series_skipped_count || 0} puladas (de ${s.series_total} séries)</p>` : ''}
        ${(s.correction_total || 0) > 0 ? `<p class="sub" style="margin-top:10px">Correção de itens já existentes: <b>${s.correction_total}</b> — ${s.correction.categoria || 0} categoria · ${s.correction.direct_source || 0} direct source/container · ${s.correction.tmdb_capa || 0} TMDB/capa · ${s.correction.buque || 0} buquê · ${s.correction.series || 0} séries · ${s.correction.episodios || 0} episódios vinculados</p>` : ''}
        ${s.mode === 'fresh' && s.wiped ? `<p class="sub" style="margin-top:10px">Do zero: <b>${s.wiped.streams || 0}</b> streams apagados · <b>${s.wiped.series_rows || 0}</b> séries apagadas · <b>${s.wiped.episode_links || 0}</b> vínculos de episódios apagados · <b>${s.wiped.categories_created || 0}</b> categorias recriadas na ordem da lista</p>` : ''}
        ${s.auto_category && s.auto_category.applied ? `<p class="sub" style="margin-top:10px">Categorização automática por ${s.auto_category.mode === 'platform' ? 'plataforma' : 'gênero'}: <b>${s.auto_category.classified || 0}</b> títulos em <b>${s.auto_category.categories_count || 0}</b> categorias (${(s.auto_category.categories || []).map(c => `${esc(c.name)}: ${c.items}`).join(' · ')}) · ${s.auto_category.reserve || 0} na reserva · ${s.auto_category.adult_excluded || 0} adultos fora da automação</p>` : ''}
        ${s.auto_category && s.auto_category.warning ? `<div class="msg show warn" style="margin-top:10px">${esc(s.auto_category.warning)}</div>` : ''}
        ${s.mode === 'advanced' && s.advanced ? `<p class="sub" style="margin-top:10px">Sincronia avançada: <b>${s.advanced.link_swapped || 0}</b> trocaram só o link (ID e categoria preservados) · <b>${s.advanced.inserted_new || 0}</b> entraram novos · <b>${s.advanced.review_left || 0}</b> ficaram para revisão · <b>${s.advanced.removed_orphans || 0}</b> removidos por sua decisão · <b>${s.advanced.adult_discarded || 0}</b> adulto(s) novo(s) descartado(s)</p>` : ''}
        ${(s.sources || []).length > 1 ? `<p class="sub" style="margin-top:10px">Mesclagem de fontes: ${s.sources.map(x => `Fonte ${x.index} (${x.method === 'api' ? 'API' : 'M3U'}${x.host ? ' · ' + esc(x.host) : ''}): ${x.kept_items} itens entraram, ${x.duplicates_skipped} repetidos ignorados`).join(' · ')}</p>` : ''}
        <p class="sub" style="margin-top:10px">Job ${esc(jobId)} — veja o relatório em Acompanhamento.</p></div>`;
    }
    return `<div class="msg show ${job.status === 'aborted' ? 'warn' : 'err'}">${esc(job.status === 'blocked' ? 'Bloqueado pela trava de quantidade — nada foi alterado.' : job.status === 'aborted' ? 'Sincronia abortada — o que já foi processado fica como está.' : 'A sincronia falhou. Veja o Log para o detalhe.')}</div>`;
  }

  function syncMetaHtml(kind, s, total) {
    // Na fase de limpeza (do zero), a barra mostra o que está
    // acontecendo sem inventar números — a limpeza é rápida.
    if (s.phase === 'baixando_lista') {
      return { html: '<span><b>Baixando as listas novas</b> das fontes configuradas…</span>', pct: 0, done: 0, tot: 0 };
    }
    if (s.phase === 'categorizacao') {
      const ac = s.auto_category || {};
      const doneAc = ac.processed || 0, totAc = ac.total || 0;
      const pctAc = totAc ? Math.round(doneAc / totAc * 100) : 0;
      return { html: `<span><b>Categorização automática</b> — identificando títulos no TMDB: <b>${doneAc}</b> / ${totAc} (${pctAc}%)</span>`, pct: pctAc, done: doneAc, tot: totAc };
    }
    if (s.phase === 'casamento') {
      return { html: '<span><b>Casando a lista nova</b> com o catálogo do banco…</span>', pct: 0, done: 0, tot: 0 };
    }
    if (s.phase === 'limpeza') {
      return { html: '<span><b>Apagando</b> todo o conteúdo antigo do XUI…</span>', pct: 0, done: 0, tot: 0 };
    }
    // Séries: SEMPRE em séries, nunca em episódios. Na fase de correção
    // a barra anda com o progresso da correção (por série).
    let done, tot, label;
    if (s.phase === 'correcao') {
      if (kind === 'series' && (s.correction_enrich_total || 0) > 0 && (s.correction_enrich_processed || 0) < s.correction_enrich_total) {
        done = s.correction_enrich_processed || 0; tot = s.correction_enrich_total; label = 'séries com TMDB/capa buscados';
      } else if (kind === 'series' && (s.correction_rows_total || 0) > 0) {
        done = s.correction_rows_processed || 0; tot = s.correction_rows_total; label = 'séries corrigidas no banco';
      } else if (kind === 'series') {
        done = s.correction_series_processed || 0; tot = s.correction_series_total || s.series_total || 0; label = 'séries verificadas';
      } else {
        done = s.correction_processed || 0; tot = s.correction_items_total || s.total || total; label = 'itens verificados';
      }
    } else if (kind === 'series') {
      done = s.series_processed || 0; tot = s.series_total || 0; label = 'séries';
    } else {
      done = s.processed || 0; tot = s.total || total; label = 'processados';
    }
    const pct = tot ? Math.round(done / tot * 100) : 0;
    const bar = tot ? `<span><b>${done}</b> / ${tot} ${label} (${pct}%)</span>` : `<span>Preparando sincronia…</span>`;
    return { html: bar +
      `<span><b>${s.inserted || 0}</b> inseridos</span><span><b>${s.updated || 0}</b> atualizados</span><span><b>${s.skipped || 0}</b> pulados</span>` + ((s.correction_total || 0) > 0 ? `<span><b>${s.correction_total}</b> corrigidos</span>` : ''), pct, done, tot };
  }

  function fmtDur(sec) {
    // 75 -> "01:15"; 3661 -> "1:01:01".
    sec = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    const p = n => String(n).padStart(2, '0');
    return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
  }

  function syncTimeHtml(startedAt, done, tot, finished) {
    // Tempo decorrido + estimativa, recalculados a cada poll a partir
    // do started_at do job e do ritmo (processados / decorrido). Sem
    // started_at (job antigo) ou sem progresso ainda, não inventa nada.
    if (!startedAt) return '';
    const el = (Date.now() - Date.parse(startedAt)) / 1000;
    if (!(el >= 0)) return '';
    if (finished || (tot && done >= tot)) return `⏱ Tempo total: ${fmtDur(el)}`;
    if (!done || !tot || done <= 0) return `⏱ ${fmtDur(el)} decorridos · calculando estimativa…`;
    const rate = done / el;
    if (!rate || !isFinite(rate)) return `⏱ ${fmtDur(el)} decorridos · calculando estimativa…`;
    return `⏱ ${fmtDur(el)} decorridos · ~${fmtDur((tot - done) / rate)} para terminar`;
  }

  function resetSyncLog() {
    // Tela de log zerada a cada sincronia nova (pedido do Alan):
    // log geral (esquerda) e adicionados/atualizados (direita)
    // começam limpos, mostrando só a execução atual. O histórico
    // anterior continua guardado nos relatórios/jobs.
    const lg = $('#sync-log');
    if (lg) lg.innerHTML = '<div class="log-line"><span class="log-msg">Baixando as listas novas das fontes…</span></div>';
    const at = $('#sync-added-text');
    if (at) at.textContent = 'Nada adicionado ainda.';
    currentAddedText = '';
  }

  function renderAdvancedPreview(job, s) {
    const out = $('#adv-preview-out');
    const adv = s.advanced || {};
    const pv = adv.preview || {};
    const c = pv.counts || {};
    const label = kind === 'movie' ? 'filmes' : 'séries';
    const list = (samples, fmt) => (samples || []).length
      ? '<ul class="sub" style="margin:6px 0 0 18px">' + samples.slice(0, 30).map(x => `<li>${fmt(x)}</li>`).join('') + ((samples.length > 30) ? `<li>… e mais exemplos no relatório</li>` : '') + '</ul>' : '';
    const layerLabel = { mapeamento: 'seu mapeamento', mesmo_nome: 'categoria de mesmo nome', genero: 'categoria do gênero', recentes: 'Recém adicionados' };
    let html = `<div class="compare"><h3>Prévia da sincronia avançada — nada foi alterado</h3>`;
    if (adv.nothing_to_do) {
      html += `<p class="sub">Sem diferença: quantidade e links iguais aos já casados. Nada para fazer.</p></div>`;
    } else {
      html += `<div class="totals" style="margin-bottom:0">
        <div class="total"><div class="num green">${c.matched || 0}</div><div class="lbl">casados — só trocam o link</div></div>
        <div class="total"><div class="num blue">${c.new || 0}</div><div class="lbl">só na lista nova</div></div>
        <div class="total"><div class="num amber">${c.orphans || 0}</div><div class="lbl">só no banco</div></div>
        <div class="total"><div class="num gray">${c.review || 0}</div><div class="lbl">para revisão</div></div>
        <div class="total"><div class="num">${c.unchanged || 0}</div><div class="lbl">já iguais</div></div>
      </div>`;
      if (kind === 'series') html += `<p class="sub" style="margin-top:8px">Episódios: ${c.episodes_changed || 0} trocam só o link · ${c.episodes_new || 0} episódios novos em séries casadas.</p>`;
      html += `<p class="sub" style="margin-top:8px"><strong>Casados</strong> mantêm ID, nome, capa, categoria e buquê — só o link muda.</p>` +
        list(pv.matched_samples, x => `${esc(x.name)} <span class="sub">(${esc(x.category || '')})</span>`);
      html += `<p class="sub" style="margin-top:10px"><strong>Só na lista nova</strong> — a categoria de destino já vem resolvida:</p>` +
        list(pv.new_samples, x => `${esc(x.name)} → <strong>${esc(x.dest_category || '')}</strong> <span class="sub">(${esc(layerLabel[x.dest_layer] || x.dest_layer || '')})</span>`);
      html += `<p class="sub" style="margin-top:10px"><strong>Só no banco</strong> — o fornecedor novo não tem estes ${label}:</p>` +
        list(pv.orphan_samples, x => `${esc(x.name)} <span class="sub">(${esc(x.category || '')})</span>`);
      if ((c.review || 0) > 0) html += `<p class="sub" style="margin-top:10px"><strong>Para revisão</strong> — casamento duvidoso, não entra no automático:</p>` +
        list(pv.review_samples, x => `${esc(x.name)} <span class="sub">(${esc(x.reason || '')})</span>`);
      html += `<p class="sub" style="margin-top:10px">${adv.adult_discarded || 0} adulto(s) novo(s) sem casamento serão descartados · o adulto que já está no banco fica como está.</p>
      <label class="select-all" style="margin-top:10px"><input type="checkbox" id="adv-include-new" ${S.advanced.new_items === 'auto' ? 'checked' : ''}> Incluir os ${c.new || 0} só na lista nova</label>
      <label class="select-all"><input type="checkbox" id="adv-remove-orphans"> Remover os ${c.orphans || 0} só no banco (sem marcar, eles ficam)</label>
      <label class="select-all"><input type="checkbox" id="adv-keep-old-apply" ${S.advanced.keep_old_link ? 'checked' : ''}> Manter o link antigo como reserva</label>
      <div class="actions" style="margin-top:12px"><button type="button" class="btn primary" id="adv-apply">Aplicar sincronia avançada</button></div>
      <div id="adv-apply-out" style="margin-top:10px"></div></div>`;
    }
    if (out) out.innerHTML = html;
    const btn = $('#adv-apply');
    if (btn) btn.onclick = async () => {
      const removeOrphans = $('#adv-remove-orphans').checked;
      if (removeOrphans && !confirm(`Remover os ${c.orphans || 0} ${label} que só estão no banco? Eles saem do XUI e dos buquês. Essa ação não pode ser desfeita.`)) return;
      btn.disabled = true;
      try {
        await saveConfig();
        const { mappings, selected, adult } = readMappingUI();
        const sources = readSourcesUI().filter(x => x.url);
        const abSel = $('#sync-adult-bouquet');
        const r = await api('/api/sync/advanced/apply', { method: 'POST', body: JSON.stringify({ kind, preview_job_id: job.id, bouquet: $('#sync-bouquet').value, adult_bouquet: abSel ? abSel.value : '', mappings, adult, selected, sources, source: sources[0]?.source || 'm3u', url: sources[0]?.url || '', advanced: S.advanced, include_new: $('#adv-include-new').checked, remove_orphans: removeOrphans, keep_old_link: $('#adv-keep-old-apply').checked }) });
        $('#sync-out').innerHTML = '<p class="sub">Aplicando a sincronia avançada…</p>';
        pollSync(r.job_id, 0);
      } catch (e) {
        btn.disabled = false;
        const ao = $('#adv-apply-out'); if (ao) ao.innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
      }
    };
    return html;
  }

  function pollSync(jobId, total) {
    resetSyncLog();
    // Mata qualquer poll anterior: sem isso, o timer da tela antiga
    // continuava escrevendo o log de outro kind nesta tela.
    if (window._syncTimer) { clearInterval(window._syncTimer); window._syncTimer = null; }
    const pw = $('#sync-progress'); pw.classList.add('show');
    const lp = $('#sync-log-panel'); if (lp) lp.hidden = false;
    const ab = $('#sync-abort');
    if (ab) ab.onclick = async () => {
      if (!confirm('Tem certeza que deseja abortar a sincronia? O que já foi processado fica como está.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#sync-out').innerHTML = '<p class="sub">Abortando sincronia…</p>'; }
      catch (e) { $('#sync-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let pollFails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        pollFails = 0;
        const s = JSON.parse(job.summary || '{}');
        const _m = syncMetaHtml(kind, s, total);
        $('#sync-fill').style.width = _m.pct + '%';
        $('#sync-meta').innerHTML = _m.html;
        const _st = $('#sync-time'); if (_st) _st.textContent = syncTimeHtml(job.started_at, _m.done, _m.tot, false);
        const lg = $('#sync-log');
        if (lg && !(s.log && s.log.length) && s.phase === 'baixando_lista') {
          lg.innerHTML = '<div class="log-line"><span class="log-msg">Baixando as listas novas das fontes…</span></div>';
        }
        if (lg && s.log && s.log.length) {
          const cls = { inserido: 't-insert', atualizado: 't-update', pulado: 't-skip' };
          lg.innerHTML = s.log.slice(-30).reverse().map(e => `<div class="log-line ${cls[e.action] || ''}"><span class="log-tag">${esc(e.action)}</span><span class="log-msg">${esc(e.name)}${e.episodes ? ' (' + (e.episodes === 1 ? '1 ep' : e.episodes + ' eps') + ')' : ''}</span></div>`).join('');
        }
        renderAdded(job, s);
        if (job.status === 'done' || job.status === 'blocked' || job.status === 'error' || job.status === 'aborted' || job.status === 'preview') {
          clearInterval(timer); window._syncTimer = null;
          $('#sync-run').disabled = false;
          const _st2 = $('#sync-time'); if (_st2) _st2.textContent = syncTimeHtml(job.started_at, _m.done, _m.tot, true);
          if (job.status === 'preview') {
            $('#sync-out').innerHTML = '<div class="msg show ok">Prévia pronta — nada foi alterado. Confira os grupos no modo Avançada e confirme para aplicar.</div>';
            renderAdvancedPreview(job, s);
            const advOpts = $('#advanced-opts'); if (advOpts) advOpts.scrollIntoView({ behavior: 'smooth', block: 'start' });
          } else {
            $('#sync-out').innerHTML = renderJobResult(job, s, jobId);
          }
        }
      } catch (e) {
        pollFails++;
        if (pollFails >= 5) { clearInterval(timer); window._syncTimer = null; $('#sync-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#sync-run').disabled = false; }
      }
    }, 2000);
    window._syncTimer = timer;
    return timer;
  }

  async function saveConfig() {
    const { mappings, selected, adult } = readMappingUI();
    const sources = readSourcesUI().filter(s => s.url);
    const bouquet = $('#sync-bouquet').value;
    const abSel = $('#sync-adult-bouquet');
    const adultBouquet = abSel ? abSel.value : '';
    const r = await api('/api/sync/config', { method: 'POST', body: JSON.stringify({ kind, sources, url: sources[0]?.url || '', bouquet, adult_bouquet: adultBouquet, mappings, adult, selected, source: sources[0]?.source || 'm3u', mode: S.mode, category_mode: S.categoryMode, advanced: S.advanced }) });
    S.bouquet = bouquet; S.adultBouquet = adultBouquet;
    return r.config;
  }

  document.querySelectorAll('#sync-source .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#sync-source .chip').forEach(x => x.classList.remove('active')); ch.classList.add('active');
    S.source = ch.dataset.source;
    markSourcesChanged();
  }));
  renderSources();
  const sourcesBox = $('#sync-sources');
  if (sourcesBox) sourcesBox.addEventListener('input', () => markSourcesChanged());
  if (!multiSource) { const urlInput0 = $('#m3u-url'); if (urlInput0) urlInput0.addEventListener('input', () => markSourcesChanged()); }
  if (sourcesBox) sourcesBox.addEventListener('click', e => {
    const row = e.target.closest('.sync-source-row');
    if (!row) return;
    const idx = [...sourcesBox.querySelectorAll('.sync-source-row')].indexOf(row);
    const methodBtn = e.target.closest('.src-methods .chip');
    if (methodBtn) {
      readSourcesUI();
      S.sources[idx].source = methodBtn.dataset.method === 'api' ? 'api' : 'm3u';
      renderSources();
      markSourcesChanged();
      return;
    }
    const actBtn = e.target.closest('[data-act]');
    if (!actBtn || actBtn.disabled) return;
    readSourcesUI();
    if (actBtn.dataset.act === 'remove' && S.sources.length > 1) S.sources.splice(idx, 1);
    if (actBtn.dataset.act === 'up' && idx > 0) [S.sources[idx - 1], S.sources[idx]] = [S.sources[idx], S.sources[idx - 1]];
    if (actBtn.dataset.act === 'down' && idx < S.sources.length - 1) [S.sources[idx + 1], S.sources[idx]] = [S.sources[idx], S.sources[idx + 1]];
    S.url = S.sources[0].url; S.source = S.sources[0].source;
    renderSources();
    markSourcesChanged();
  });
  const sourceAdd = $('#source-add');
  if (sourceAdd) sourceAdd.onclick = () => {
    readSourcesUI();
    if (S.sources.length >= 10) return;
    S.sources.push({ url: '', source: 'm3u' });
    renderSources();
    markSourcesChanged();
    const inputs = document.querySelectorAll('#sync-sources .src-url');
    if (inputs.length) inputs[inputs.length - 1].focus();
  };
  document.querySelectorAll('#sync-mode .chip').forEach(ch => ch.addEventListener('click', () => {
    S.mode = ['fresh', 'advanced'].includes(ch.dataset.mode) ? ch.dataset.mode : 'update';
    updateModeUI();
  }));
  const advKeep = $('#adv-keep-old');
  if (advKeep) advKeep.addEventListener('change', () => { S.advanced.keep_old_link = advKeep.checked; });
  document.querySelectorAll('#adv-new-items .chip').forEach(ch => ch.addEventListener('click', () => {
    S.advanced.new_items = ch.dataset.advNew === 'auto' ? 'auto' : 'ask';
    updateModeUI();
  }));
  updateModeUI();
  document.querySelectorAll('#sync-category-mode .chip').forEach(ch => ch.addEventListener('click', () => {
    S.categoryMode = ['platform', 'genre'].includes(ch.dataset.catMode) ? ch.dataset.catMode : 'manual';
    updateCategoryModeUI();
    if (S.categoryMode !== 'manual') loadCategoryPreview();
  }));
  const catPreviewBtn = $('#cat-mode-preview');
  if (catPreviewBtn) catPreviewBtn.onclick = () => loadCategoryPreview();
  updateCategoryModeUI();
  if (S.categoryMode !== 'manual') loadCategoryPreview();
  initCoverLogo(kind);
  initTop10(kind);
  initPromo(kind);
  try {
    const ar = await api('/api/auto-sync?kind=' + kind);
    if (ar.config) { $('#auto-enabled').checked = !!ar.config.enabled; $('#auto-time').value = ar.config.time || '03:00'; }
  } catch (e) { /* sem automática salva ainda */ }
  // Telegram: bot central do AlpSync (destinos deste painel) +
  // liga/desliga por tipo.
  const tgOut = (html) => { $('#tg-out').innerHTML = html; };
  function renderTgDestinations(status) {
    const dests = (status && status.destinations) || { active: [], pending: [] };
    const box = $('#tg-destinations');
    if (!box) return;
    let html = '';
    if (dests.pending.length) {
      html += '<p class="sub"><strong>Destino aguardando confirmação</strong> — confira se é o seu e confirme:</p>' +
        dests.pending.map(d => `<div class="actions" style="margin-top:6px;align-items:center"><span><strong>${esc(d.title || d.chat_id)}</strong> (${esc(d.chat_type_label)})</span><button type="button" class="btn primary" data-tg-confirm="${d.id}">Confirmar</button><button type="button" class="btn secondary" data-tg-remove="${d.id}">Recusar</button></div>`).join('');
    }
    if (dests.active.length) {
      html += '<p class="sub" style="margin-top:8px"><strong>Destinos conectados</strong> (recebem os avisos deste painel):</p>' +
        dests.active.map(d => `<div class="actions" style="margin-top:6px;align-items:center"><span>✅ <strong>${esc(d.title || d.chat_id)}</strong> (${esc(d.chat_type_label)})</span><button type="button" class="btn secondary" data-tg-remove="${d.id}">Desvincular</button></div>`).join('');
    }
    if (!dests.pending.length && !dests.active.length) {
      html = '<p class="sub">Nenhum destino conectado ainda. Clique em <strong>Conectar Telegram</strong> para ligar o seu privado, grupo ou canal.</p>';
    }
    box.innerHTML = html;
    box.querySelectorAll('[data-tg-confirm]').forEach(btn => btn.onclick = async () => {
      try {
        const r = await api(`/api/telegram/destinations/${btn.dataset.tgConfirm}/confirm`, { method: 'POST' });
        renderTgDestinations(r.status);
        tgOut(`<div class="msg show ok">Destino confirmado! O bot já avisou lá que está conectado. Clique em <strong>Testar bot</strong> para conferir.${r.warning ? ' ' + esc(r.warning) : ''}</div>`);
      } catch (e) { tgOut(`<div class="msg show err">${esc(e.message)}</div>`); }
    });
    box.querySelectorAll('[data-tg-remove]').forEach(btn => btn.onclick = async () => {
      try {
        const r = await api(`/api/telegram/destinations/${btn.dataset.tgRemove}`, { method: 'DELETE' });
        renderTgDestinations(r.status);
        tgOut('<div class="msg show ok">Destino removido. Ele não recebe mais os avisos deste painel.</div>');
      } catch (e) { tgOut(`<div class="msg show err">${esc(e.message)}</div>`); }
    });
  }
  renderTgDestinations(tgCfg);
  $('#tg-refresh').onclick = async () => {
    try {
      const st = await api('/api/telegram');
      renderTgDestinations(st);
      tgOut('<div class="msg show ok">Destinos atualizados.</div>');
    } catch (e) { tgOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#tg-connect').onclick = async () => {
    $('#tg-connect-out').innerHTML = '<p class="sub">Gerando código de conexão…</p>';
    try {
      const r = await api('/api/telegram/connect', { method: 'POST' });
      $('#tg-connect-out').innerHTML = `
        <div class="msg show ok">Código gerado — vale por ${r.expires_in_minutes} minutos e só pode ser usado uma vez.</div>
        ${stepsHtml([
          `<strong>Privado:</strong> clique em <a href="${esc(r.link)}" target="_blank" rel="noopener">abrir o bot @${esc(r.username)}</a> e aperte <strong>Iniciar</strong> no Telegram.`,
          `<strong>Grupo ou canal:</strong> adicione o bot <strong>@${esc(r.username)}</strong> como administrador e envie lá dentro: <code>/vincular ${esc(r.code)}</code>`,
          'Volte aqui e clique em <strong>Atualizar destinos</strong> — o destino aparece aguardando confirmação. Confira o nome e clique em <strong>Confirmar</strong>.',
          'Depois clique em <strong>Testar bot</strong> para receber a mensagem de teste.'
        ])}`;
    } catch (e) { $('#tg-connect-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#tg-test-bot').onclick = async () => {
    tgOut('<p class="sub">Enviando mensagem de teste pelo bot…</p>');
    try {
      const r = await api('/api/telegram/test-bot', { method: 'POST' });
      const lines = (r.results || []).map(x => `${x.ok ? '✅' : '❌'} <strong>${esc(x.destination.title || x.destination.chat_id)}</strong> (${esc(x.destination.chat_type_label)}): ${esc(x.message)}`).join('<br>');
      tgOut(`<div class="msg show ${r.ok ? 'ok' : 'err'}">${esc(r.message)}${lines ? '<br>' + lines : ''}</div>`);
    } catch (e) { tgOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#tg-save-enabled').onclick = async () => {
    try {
      const enabled = { ...tgEnabled, [kind]: $('#tg-enabled').checked };
      const r = await api('/api/telegram', { method: 'POST', body: JSON.stringify({ enabled }) });
      tgEnabled = r.status.enabled || {};
      renderTgDestinations(r.status);
      tgOut('<div class="msg show ok">Avisos do Telegram salvos para esta sincronia.</div>');
    } catch (e) { tgOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#auto-save').onclick = async () => {
    try {
      const r = await api('/api/auto-sync', { method: 'POST', body: JSON.stringify({ kind, enabled: $('#auto-enabled').checked, time: $('#auto-time').value }) });
      $('#auto-out').innerHTML = '<div class="msg show ok">' + (r.config.enabled ? `Sincronia automática ligada — todo dia às ${esc(r.config.time)} (Brasília).` : 'Sincronia automática desligada.') + '</div>';
    } catch (e) { $('#auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#cfg-load').onclick = async () => {
    try {
      const r = await api('/api/sync/config?kind=' + kind);
      if (!r.config) { $('#m3u-out').innerHTML = `<div class="msg show">Nenhuma configuração salva para ${syncKindLabel(kind).toLowerCase()}. Leia ${multiSource ? 'os links' : 'o link'} e configure as categorias.</div>`; return; }
      S.mappings = { ...(r.config.mappings || {}) }; S.selected = new Set(r.config.selected || []);
      S.adult = { ...(r.config.adult || {}) };
      if (Array.isArray(r.config.sources) && r.config.sources.length) {
        S.sources = r.config.sources.map(s => ({ url: s.url || '', source: s.source === 'api' ? 'api' : 'm3u' }));
      } else if (r.config.url) {
        S.sources = [{ url: r.config.url, source: r.config.source === 'api' ? 'api' : 'm3u' }];
      }
      S.url = S.sources[0]?.url || ''; S.source = S.sources[0]?.source || 'm3u';
      renderSources();
      if (!multiSource) {
        const urlInput = $('#m3u-url'); if (urlInput) urlInput.value = S.url;
        document.querySelectorAll('#sync-source .chip').forEach(x => x.classList.toggle('active', x.dataset.source === S.source));
      }
      if (r.config.mode) { S.mode = ['fresh', 'advanced'].includes(r.config.mode) ? r.config.mode : 'update'; if (r.config.advanced) S.advanced = { keep_old_link: !!r.config.advanced.keep_old_link, new_items: r.config.advanced.new_items === 'auto' ? 'auto' : 'ask' }; updateModeUI(); }
      if (r.config.category_mode) { S.categoryMode = ['platform', 'genre'].includes(r.config.category_mode) ? r.config.category_mode : 'manual'; updateCategoryModeUI(); }
      if (r.config.adult_bouquet !== undefined) S.adultBouquet = r.config.adult_bouquet;
      $('#sync-bouquet').value = r.config.bouquet || $('#sync-bouquet').value;
      const abSel2 = $('#sync-adult-bouquet');
      if (abSel2) abSel2.value = r.config.adult_bouquet || '';
      markSourcesChanged();
      $('#m3u-out').innerHTML = `<div class="msg show ok">Configuração salva carregada${multiSource ? ` (${S.sources.length} fonte(s) em ordem de prioridade)` : ''}. Clique em ${multiSource ? 'Ler links' : 'Ler link'} para aplicar o mapeamento às categorias.</div>`;
    } catch (e) { $('#m3u-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };

  $('#m3u-read').onclick = async () => {
    const sources = readSourcesUI().filter(s => s.url);
    if (!sources.length) { $('#m3u-out').innerHTML = `<div class="msg show err">Informe o link da ${multiSource ? 'Fonte 1' : 'lista'} para ler.</div>`; return; }
    $('#m3u-out').innerHTML = `<p class="sub">${multiSource ? `Lendo ${sources.length} fonte(s) e mesclando em ordem de prioridade…` : 'Lendo a lista inteira…'}</p>`;
    try {
      const r = await api('/api/m3u/read', { method: 'POST', body: JSON.stringify({ sources, url: sources[0].url, kind, source: sources[0].source }) });
      state.m3u = r;
      applyReadResult(r);
    } catch (e) { if (!e.cancelled) $('#m3u-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };

  $('#cfg-save').onclick = async () => {
    try { await saveConfig(); $('#sync-out').innerHTML = '<div class="msg show ok">Configuração salva — da próxima vez ela já vem preenchida, com as fontes na mesma ordem de prioridade.</div>'; }
    catch (e) { $('#sync-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };

  $('#sync-run').onclick = async () => {
    try {
      await saveConfig();
      const { mappings, selected, adult } = readMappingUI();
      if (!selected.length) { $('#sync-out').innerHTML = '<div class="msg show err">Marque ao menos uma categoria para sincronizar.</div>'; return; }
      // Do zero: confirmação forte, com os números de agora — é destrutivo.
      if (S.mode === 'fresh' && kind !== 'channel') {
        const tc = state.m3u && state.m3u.target_counts ? state.m3u.target_counts : null;
        const plural = kind === 'movie' ? 'filmes' : 'séries';
        const n = tc ? (kind === 'movie' ? tc.movie : tc.series) : '?';
        if (!confirm(`ATENÇÃO — sincronia DO ZERO: isso vai APAGAR TODOS os ${plural} do XUI One (${n} no banco agora) e TODAS as categorias de ${plural}, e depois sincronizar tudo de novo do zero a partir da lista. As categorias serão recriadas na ordem da lista. Essa ação não pode ser desfeita.\n\nTem certeza que deseja apagar tudo e começar do zero?`)) return;
      }
      $('#sync-run').disabled = true;
      resetSyncLog();
      const lp0 = $('#sync-log-panel'); if (lp0) lp0.hidden = false;
      $('#sync-out').innerHTML = '<p class="sub">Iniciando sincronia…</p>';
      const abSel3 = $('#sync-adult-bouquet');
      const sources = readSourcesUI().filter(s => s.url);
      if (!sources.length) { $('#sync-out').innerHTML = `<div class="msg show err">Informe o link da ${multiSource ? 'Fonte 1' : 'lista'} antes de sincronizar.</div>`; $('#sync-run').disabled = false; return; }
      const r = await api('/api/sync/' + kind, { method: 'POST', body: JSON.stringify({ bouquet: $('#sync-bouquet').value, adult_bouquet: abSel3 ? abSel3.value : '', mappings, adult, selected, sources, source: sources[0].source, url: sources[0].url, mode: S.mode, category_mode: S.categoryMode, advanced: S.advanced }) });
      if (r.status === 'blocked' || r.blocked_by_quantity_gate) {
        $('#sync-out').innerHTML = `<div class="verdict equal">${badge('bloqueado', 'warn')} Sem diferença de quantidade — nada foi alterado.</div>`;
        $('#sync-run').disabled = false;
        return;
      }
      pollSync(r.job_id, r.total || 0);
    } catch (e) { $('#sync-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#sync-run').disabled = false; }
  };

  const cpBtn = $('#sync-copy');
  if (cpBtn) cpBtn.onclick = async () => {
    const out = $('#sync-copy-out');
    const txt = currentAddedText || '';
    if (!txt.trim()) { if (out) out.textContent = 'Nada para copiar ainda.'; return; }
    const done = () => { if (out) { out.textContent = 'Copiado! Pode colar no WhatsApp.'; setTimeout(() => { out.textContent = ''; }, 4000); } };
    try { await navigator.clipboard.writeText(txt); done(); return; } catch (e) { /* cai no fallback */ }
    const ta = document.createElement('textarea');
    ta.value = txt; ta.style.position = 'fixed'; ta.style.opacity = '0';
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); done(); }
    catch (e2) { if (out) out.textContent = 'Não foi possível copiar automaticamente — selecione o texto e copie.'; }
    ta.remove();
  };

  // Troca de tela: mata qualquer poll de sincronia de outra tela (ele
  // continuaria escrevendo o log de outro kind nesta tela) e limpa as
  // caixas, que só recebem o log do job deste kind.
  if (window._syncTimer) { clearInterval(window._syncTimer); window._syncTimer = null; }
  const _lg0 = $('#sync-log'); if (_lg0) _lg0.innerHTML = '<div class="log-line"><span class="log-msg">Aguardando itens…</span></div>';
  const _at0 = $('#sync-added-text'); if (_at0) _at0.textContent = 'Nada adicionado ainda.';

  // ---- Ao abrir a tela: configuração salva + sincronia em andamento ----
  // A configuração (buquê + categorias/mapeamento) já vem preenchida do
  // snapshot guardado, sem precisar ler o link de novo; e se houver uma
  // sincronia rodando, a tela volta mostrando o progresso de onde estava.
  // Indicador enquanto a configuração salva carrega (o resumo já vem
  // pré-calculado do servidor; sem snapshot, volta a mensagem padrão).
  const _mw = $('#map-wrap');
  if (_mw) _mw.innerHTML = '<div class="empty">Carregando configuração salva…</div>';
  try {
    const snap = await api('/api/m3u/snapshot?kind=' + kind).catch(() => null);
    if (snap && snap.saved_config && (snap.category_counts || []).length) {
      state.m3u = snap;
      applyReadResult(snap);
      $('#sync-out').innerHTML = snap.sources_stale
        ? '<div class="msg show warn">Configuração salva carregada, mas as fontes mudaram desde a última leitura — clique em Ler links para atualizar a prévia da mesclagem e as categorias antes de sincronizar.</div>'
        : '<div class="msg show ok">Configuração salva carregada da última leitura — confira o mapeamento e clique em Iniciar sincronia. Só leia os links de novo se alguma lista mudou.</div>';
    } else if (_mw) {
      _mw.innerHTML = `<div class="empty">${multiSource ? 'Leia os links primeiro para ver as categorias da mesclagem.' : 'Leia o link primeiro para ver as categorias da lista.'}</div>`;
    }
  } catch (e) { if (_mw) _mw.innerHTML = `<div class="empty">${multiSource ? 'Leia os links primeiro para ver as categorias da mesclagem.' : 'Leia o link primeiro para ver as categorias da lista.'}</div>`; }
  try {
    const jobs = await api('/api/jobs');
    const mine = (jobs.jobs || []).filter(j => j.kind === kind);
    const running = mine.find(j => j.status === 'running');
    if (running) {
      const s = JSON.parse(running.summary || '{}');
      $('#sync-run').disabled = true;
      $('#sync-out').innerHTML = '<p class="sub">Sincronia em andamento — retomando o progresso…</p>';
      pollSync(running.id, s.total || 0);
    }
  } catch (e) { /* sem jobs ainda */ }
}

/* ---------------- Montar canais ---------------- */
async function vMontar() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Antes de sincronizar</span>
    <h1>Montar canais</h1>
    <p>Monte cada canal a partir de duas ou mais listas-fonte, em ordem de prioridade. O mesmo canal nas fontes vira um só canal: a fonte 1 é o <strong>link principal</strong> e as demais viram <strong>backup</strong>.</p></div>
  ${stepsHtml(['Cadastre as fontes em ordem de prioridade (1 = principal).', 'Clique em Montar canais e confira o principal e os backups.', 'Aplique a montagem — ela vai para a sincronia de Canais.'])}
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 2l9 5-9 5-9-5 9-5z"/><path d="M3 12l9 5 9-5"/><path d="M3 17l9 5 9-5"/></svg></span>
    <div><h2>Fontes de canais</h2><p class="sub">Listas M3U de lugares diferentes, em ordem de prioridade</p></div></div></div>
    ${[1, 2, 3].map(i => `<div class="builder-source"><span class="priority-badge">${i}</span>
      <div><div class="builder-source-fields"><div class="field"><label>${i === 1 ? 'Fonte 1 — principal' : i === 2 ? 'Fonte 2 — backup' : 'Fonte 3 — opcional'}</label><input id="src${i}" type="url" placeholder="https://.../fonte${i}.m3u"></div></div></div></div>`).join('')}
    <div class="actions"><button class="btn primary" id="montar-go">Montar canais</button></div>
    <div id="montar-out" style="margin-top:14px"></div></div>`;
  $('#montar-go').onclick = async () => {
    const sources = [$('#src1').value, $('#src2').value, $('#src3').value].filter(Boolean);
    $('#montar-out').innerHTML = '<p class="sub">Lendo fontes…</p>';
    try {
      const r = await api('/api/tools/montar', { method: 'POST', body: JSON.stringify({ sources }) });
      window._mounted = r.mounted;
      const withBk = r.mounted.filter(m => m.backups.length).length;
      $('#montar-out').innerHTML = `
      <div class="builder-stats">
        <div class="stat"><div class="k">Canais montados</div><div class="v">${r.mounted.length}</div></div>
        <div class="stat"><div class="k">Com backup</div><div class="v">${withBk}</div></div>
        <div class="stat"><div class="k">Só principal</div><div class="v">${r.mounted.length - withBk}</div></div>
      </div>
      <div class="item-list">${r.mounted.slice(0, 50).map(m => `<div class="assembled-card">
        <div class="assembled-head"><div class="assembled-title"><div><div class="title">${esc(m.name)}</div><div class="meta">${m.backups.length ? m.backups.length + ' backup(s)' : 'só o principal'}</div></div></div></div>
        <div class="link-stack">
          <div class="link-line principal"><span class="role">Principal</span><div><div class="src">Fonte 1</div><div class="u">${esc(m.main)}</div></div></div>
          ${m.backups.map((b, i) => `<div class="link-line backup"><span class="role">Backup ${i + 1}</span><div><div class="src">Fonte ${i + 2}</div><div class="u">${esc(b)}</div></div></div>`).join('')}
        </div></div>`).join('')}</div>
      <div class="actions"><button class="btn primary" id="montar-apply" style="margin-top:12px">Aplicar montagem ao alvo</button></div><div id="montar-res"></div>`;
      $('#montar-apply').onclick = async () => {
        const res = await api('/api/tools/montar/apply', { method: 'POST', body: JSON.stringify({ mounted: window._mounted }) });
        $('#montar-res').innerHTML = `<p>${badge('aplicado', 'ok')} ${res.inserted} novos · ${res.updated} atualizados</p>`;
      };
    } catch (e) { $('#montar-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
}

/* ---------------- EPG ---------------- */
/* Passo 1 — Verificar EPG (só o EPG que já está no SQL do XUI):
   mostra só os totais (canais, com EPG, sem EPG, sem EPG com guia,
   sem EPG sem guia). Passo 2 — Aplicar EPG: verifica canal por canal
   por trás do pano (pega o nome, pesquisa no EPG, aplica se tiver
   guia, pula se não tiver) e aplica em todos de uma vez. Não há lista
   de canais sem EPG nem associação manual de um canal só. */
async function vEpg() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>EPG</h1>
    <p>Verifique quais canais estão sem guia de programação no EPG que já está no XUI e aplique o guia em todos eles de uma vez.</p></div>
  <div class="tool-grid">
    <div class="tool-box"><h3>Importar EPG</h3>
      <p class="sub">Cadastra no seu XUI as fontes <b>AlpSync EPG 1</b> e <b>AlpSync EPG 2</b> com o link da grade de programação externa — igual ao cadastro da tela de EPG's do XUI. O próprio XUI baixa a grade pelo link e atualiza sozinho no cron dele; os guias já ficam disponíveis na hora para verificar e aplicar nos passos ao lado. A fonte que você já tem não é apagada nem alterada.</p>
      <div class="actions"><button class="btn primary" id="epg-import">Importar EPG</button></div>
      <div id="epg-import-out" style="margin-top:10px"></div>
    </div>
    <div class="tool-box"><h3>Passo 1 — Verificar EPG</h3>
      <p class="sub">Lê todos os canais ao vivo e confere qual não tem EPG, usando só o EPG que já está no banco do XUI. Nada é alterado nesta etapa.</p>
      <div class="actions"><button class="btn primary" id="epg-check">Verificar EPG</button></div>
      <div id="epg-check-out" style="margin-top:10px"></div>
      <div id="epg-totals" style="margin-top:12px"></div>
    </div>
    <div class="tool-box"><h3>Passo 2 — Aplicar EPG</h3>
      <p class="sub">Aplica o guia em todos os canais sem EPG que têm guia correspondente no XUI. Canais sem guia não são alterados, e canais que já têm EPG nunca são tocados.</p>
      <div class="actions"><button class="btn primary" id="epg-apply" disabled>Aplicar EPG</button></div>
      <div id="epg-apply-out" style="margin-top:10px"></div>
    </div>
  </div>
`;
  let lastCheck = null;
  const runCheck = async () => {
    $('#epg-check-out').innerHTML = '<p class="sub">Verificando todos os canais…</p>';
    try {
      const r = await api('/api/tools/epg/check', { method: 'POST', body: '{}' });
      lastCheck = r;
      $('#epg-totals').innerHTML = `<div class="totals">
        <div class="total"><div class="num">${r.total}</div><div class="lbl">canais ao vivo</div></div>
        <div class="total"><div class="num green">${r.with_epg}</div><div class="lbl">com EPG</div></div>
        <div class="total"><div class="num amber">${r.without_epg}</div><div class="lbl">sem EPG</div></div>
        <div class="total"><div class="num blue">${r.with_guide}</div><div class="lbl">sem EPG, com guia</div></div>
        <div class="total"><div class="num gray">${r.without_guide}</div><div class="lbl">sem EPG, sem guia</div></div></div>`;
      $('#epg-check-out').innerHTML = r.with_guide === 0 && r.without_epg > 0
        ? `<div class="msg show">Nenhum canal sem EPG tem guia correspondente na fonte EPG atual (${esc((r.sources[0] || {}).name || 'EPG')}). Os guias do XUI cobrem ${r.guides_with_data} canais com programação — os demais canais não têm guia nessa fonte.</div>`
        : `<div class="msg show ok">Verificação concluída — ${r.with_guide} canais sem EPG têm guia correspondente.</div>`;
      $('#epg-apply').disabled = r.with_guide === 0;
    } catch (e) { $('#epg-check-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#epg-import').onclick = async () => {
    if (!confirm('Cadastrar no seu XUI as fontes AlpSync EPG 1 e AlpSync EPG 2 com o link da grade externa? O XUI atualiza a grade sozinho pelo link. A fonte que você já tem não é alterada.')) return;
    $('#epg-import-out').innerHTML = '<p class="sub">Cadastrando as fontes AlpSync EPG 1 e AlpSync EPG 2 no XUI…</p>';
    try {
      const r = await api('/api/tools/epg/import', { method: 'POST', body: '{}' });
      const filled = (r.sources || []).filter(s => s.filled).length;
      const fillMsg = filled
        ? `${r.channels_imported} canais de guia e ${r.programmes_imported} programas já preenchidos.`
        : 'A grade não baixou agora aqui, mas as fontes ficaram cadastradas e o XUI busca pelo link no cron dele.';
      $('#epg-import-out').innerHTML = `<div class="msg show ok">Fontes <b>AlpSync EPG 1</b> e <b>AlpSync EPG 2</b> cadastradas no seu XUI com os links da grade — o XUI atualiza sozinho no cron dele. ${fillMsg} Canais sem EPG com guia correspondente: ${r.before.with_guide} antes, ${r.after.with_guide} agora. Verifique e aplique nos passos ao lado.</div>`;
      await runCheck();
    } catch (e) { $('#epg-import-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#epg-check').onclick = runCheck;
  $('#epg-apply').onclick = async () => {
    if (!lastCheck || !lastCheck.with_guide) return;
    if (!confirm(`Aplicar EPG em ${lastCheck.with_guide} canais? ${lastCheck.without_guide} canais não têm guia correspondente e não serão alterados.`)) return;
    $('#epg-apply-out').innerHTML = '<p class="sub">Aplicando EPG…</p>';
    try {
      const r = await api('/api/tools/epg/apply', { method: 'POST', body: JSON.stringify({}) });
      $('#epg-apply-out').innerHTML = `<div class="msg show ok">EPG aplicado em ${r.applied} canais. ${r.without_guide} canais não tinham guia correspondente e não foram alterados.</div>`;
      await runCheck();
    } catch (e) { $('#epg-apply-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
}

/* ---------------- Correção TMDB ---------------- */
/* Verifica filmes/séries sem TMDB/capa/metadados e corrige em segundo
   plano (job com progresso, log ao vivo, aborto e relatório — igual às
   sincronias; atualizar a página retoma o acompanhamento). Nas séries,
   corrige também os episódios (nome, sinopse, foto, data e nota). */
async function vTmdb() {
  if (window._tmdbTimer) { clearInterval(window._tmdbTimer); window._tmdbTimer = null; }
  let kind = 'movie';
  let lastCheck = null;
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Correção TMDB</h1>
    <p>Encontra filmes e séries sem TMDB, capa ou metadados e completa o que falta buscando no TMDB com a chave já configurada no seu XUI. Nas séries, corrige também os episódios: nome, sinopse, foto, data de exibição e nota. Só preenche o que está faltando — nada que já está bom é sobrescrito, e links, categorias e buquês não são tocados.</p></div>
  ${stepsHtml(['Escolha Filmes ou Séries e clique em Verificar para ver os números (nada é alterado).', 'Clique em Corrigir: a correção roda em segundo plano, com barra de progresso e log ao vivo.', 'Confira o relatório final: corrigidos, não encontrados no TMDB e erros.'])}
  <div class="panel"><div class="panel-head"><div class="head-left"><div>
    <h2>O que corrigir</h2><p class="sub">Filmes ou séries do XUI conectado</p></div></div></div>
    <div class="chips" id="tmdb-kind">
      <button type="button" class="chip active" data-kind="movie">Filmes</button>
      <button type="button" class="chip" data-kind="series">Séries (com episódios)</button>
    </div>
    <div class="actions">
      <button class="btn primary" id="tmdb-check">Verificar</button>
      <button class="btn primary" id="tmdb-fix" disabled>Corrigir</button>
    </div>
    <div id="tmdb-check-out" style="margin-top:12px"></div>
    <div id="tmdb-totals" style="margin-top:12px"></div>
    <div class="progress-wrap" id="tmdb-progress"><div class="progress-track"><div class="progress-fill" id="tmdb-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="tmdb-meta"></div><div class="progress-time" id="tmdb-time"></div></div>
    <div id="tmdb-out" style="margin-top:12px"></div>
  </div>
  <div class="panel" id="tmdb-log-panel" hidden style="margin-top:14px"><div class="panel-head"><div class="head-left"><div>
    <h2>Log da correção</h2><p class="sub">Acompanhe ao vivo o que está sendo corrigido</p></div></div>
    <button class="btn secondary" id="tmdb-abort">Abortar correção</button></div>
    <div class="log-box" id="tmdb-log"><div class="log-line"><span class="log-msg">Aguardando itens…</span></div></div>
  </div>`;

  const label = () => kind === 'movie' ? 'filmes' : 'séries';
  function fmtDur(sec) {
    sec = Math.max(0, Math.round(sec || 0));
    const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60;
    const p = n => String(n).padStart(2, '0');
    return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`;
  }
  function timeHtml(startedAt, done, tot, finished) {
    if (!startedAt) return '';
    const el = (Date.now() - Date.parse(startedAt)) / 1000;
    if (!(el >= 0)) return '';
    if (finished || (tot && done >= tot)) return `⏱ Tempo total: ${fmtDur(el)}`;
    if (!done || !tot) return `⏱ ${fmtDur(el)} decorridos · calculando estimativa…`;
    const rate = done / el;
    if (!rate || !isFinite(rate)) return `⏱ ${fmtDur(el)} decorridos · calculando estimativa…`;
    return `⏱ ${fmtDur(el)} decorridos · ~${fmtDur((tot - done) / rate)} para terminar`;
  }
  function renderTotals(r) {
    const b = r.breakdown || {};
    let html = `<div class="totals">
      <div class="total"><div class="num">${r.total}</div><div class="lbl">${label()} no XUI</div></div>
      <div class="total"><div class="num amber">${r.missing}</div><div class="lbl">sem TMDB/capa/metadados</div></div>
      <div class="total"><div class="num green">${r.complete}</div><div class="lbl">completos</div></div>
      <div class="total"><div class="num blue">${b.sem_tmdb || 0}</div><div class="lbl">sem TMDB id</div></div>
      <div class="total"><div class="num gray">${b.sem_capa || 0}</div><div class="lbl">sem capa</div></div></div>`;
    if (kind === 'series') {
      const eb = r.episodes_breakdown || {};
      html += `<div class="totals">
        <div class="total"><div class="num">${r.episodes_total || 0}</div><div class="lbl">episódios no XUI</div></div>
        <div class="total"><div class="num amber">${r.episodes_missing || 0}</div><div class="lbl">episódios sem metadados</div></div>
        <div class="total"><div class="num green">${r.episodes_complete || 0}</div><div class="lbl">episódios completos</div></div>
        <div class="total"><div class="num blue">${eb.sem_nome || 0}</div><div class="lbl">episódios sem nome</div></div>
        <div class="total"><div class="num gray">${eb.sem_foto || 0}</div><div class="lbl">episódios sem foto</div></div></div>`;
    }
    $('#tmdb-totals').innerHTML = html;
  }
  function renderResult(job, s) {
    if (job.status === 'done' || job.status === 'aborted') {
      const perSeries = (s.series_corrected || []).length
        ? `<p class="sub" style="margin-top:10px">Corrigido por série:</p><div class="item-list">${s.series_corrected.slice(0, 50).map(e => `<div class="log-line"><span class="log-msg">› ${esc(e.name)} (${[e.series ? 'série' : '', e.episodes ? e.episodes + ' episódio(s)' : ''].filter(Boolean).join(' · ')})</span></div>`).join('')}</div>${s.series_overflow ? `<p class="sub">(+ ${s.series_overflow} outras séries)</p>` : ''}`
        : '';
      const notFound = (s.not_found_examples || []).length
        ? `<p class="sub" style="margin-top:10px">Não encontrados no TMDB (exemplos): ${s.not_found_examples.slice(0, 20).map(esc).join(' · ')}</p>` : '';
      return `<div class="compare"><h3>${job.status === 'aborted' ? 'Correção abortada — o que já foi corrigido fica' : 'Resultado da correção TMDB'}</h3>
        <div class="totals" style="margin-bottom:0">
          <div class="total"><div class="num green">${s.corrected || 0}</div><div class="lbl">corrigidos</div></div>
          <div class="total"><div class="num amber">${s.not_found || 0}</div><div class="lbl">não encontrados</div></div>
          <div class="total"><div class="num gray">${s.errors || 0}</div><div class="lbl">erros</div></div>
          <div class="total"><div class="num blue">${s.unchanged || 0}</div><div class="lbl">sem alteração</div></div>
          ${kind === 'series' ? `<div class="total"><div class="num">${s.episodes_corrected || 0}</div><div class="lbl">episódios corrigidos</div></div>` : ''}
        </div>${perSeries}${notFound}
        <p class="sub" style="margin-top:10px">Relatório completo em Acompanhamento → Relatório.</p></div>`;
    }
    return `<div class="msg show err">A correção falhou. ${esc((s.details || []).join(' ') || 'Veja o Log para o detalhe.')}</div>`;
  }
  function setKind(k) {
    kind = k;
    document.querySelectorAll('#tmdb-kind .chip').forEach(x =>
      x.classList.toggle('active', x.dataset.kind === k));
  }
  function poll(jobId) {
    if (window._tmdbTimer) { clearInterval(window._tmdbTimer); window._tmdbTimer = null; }
    $('#tmdb-progress').classList.add('show');
    $('#tmdb-log-panel').hidden = false;
    $('#tmdb-fix').disabled = true;
    $('#tmdb-check').disabled = true;
    document.querySelectorAll('#tmdb-kind .chip').forEach(x => x.disabled = true);
    $('#tmdb-abort').onclick = async () => {
      if (!confirm('Tem certeza que deseja abortar a correção? O que já foi corrigido fica como está.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#tmdb-out').innerHTML = '<p class="sub">Abortando correção…</p>'; }
      catch (e) { $('#tmdb-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        if (fails) $('#tmdb-out').innerHTML = '<p class="sub">Correção em andamento no servidor — pode fechar esta tela, ela continua rodando.</p>';
        fails = 0;
        const s = JSON.parse(job.summary || '{}');
        const done = s.processed || 0, tot = s.total || 0;
        const pct = tot ? Math.round(done / tot * 100) : 0;
        $('#tmdb-fill').style.width = pct + '%';
        $('#tmdb-meta').innerHTML = (tot
          ? `<span><b>${done}</b> / ${tot} itens com falta (${pct}%)</span>`
          : '<span>Preparando correção…</span>') +
          `<span><b>${s.corrected || 0}</b> corrigidos</span><span><b>${s.not_found || 0}</b> não encontrados</span><span><b>${s.errors || 0}</b> erros</span>`;
        const finished = ['done', 'error', 'aborted'].includes(job.status);
        $('#tmdb-time').textContent = timeHtml(job.started_at, done, tot, finished);
        const lg = $('#tmdb-log');
        if (lg && s.log && s.log.length) {
          const cls = { corrigido: 't-insert', 'não encontrado': 't-skip', erro: 't-error', 'sem alteração': 't-info' };
          lg.innerHTML = s.log.slice(-30).reverse().map(e => `<div class="log-line ${cls[e.action] || ''}"><span class="log-tag">${esc(e.action)}</span><span class="log-msg">${esc(e.name)}</span></div>`).join('');
        }
        if (finished) {
          clearInterval(timer); window._tmdbTimer = null;
          $('#tmdb-fix').disabled = false;
          $('#tmdb-check').disabled = false;
          document.querySelectorAll('#tmdb-kind .chip').forEach(x => x.disabled = false);
          $('#tmdb-out').innerHTML = renderResult(job, s);
        }
      } catch (e) {
        // Perder a conexão não para a correção: ela roda no servidor.
        // A tela só avisa e continua tentando retomar o acompanhamento.
        fails++;
        $('#tmdb-out').innerHTML = '<div class="msg show warn">Conexão com o painel perdida — a correção continua rodando no servidor. Tentando retomar o acompanhamento…</div>';
      }
    }, 2000);
    window._tmdbTimer = timer;
  }
  document.querySelectorAll('#tmdb-kind .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#tmdb-kind .chip').forEach(x => x.classList.remove('active'));
    ch.classList.add('active');
    kind = ch.dataset.kind;
    lastCheck = null;
    $('#tmdb-fix').disabled = true;
    $('#tmdb-totals').innerHTML = '';
    $('#tmdb-check-out').innerHTML = '';
    resume();
  }));
  $('#tmdb-check').onclick = async () => {
    $('#tmdb-check-out').innerHTML = `<p class="sub">Verificando ${label()} no XUI…</p>`;
    try {
      const r = await api('/api/tools/tmdb/check', { method: 'POST', body: JSON.stringify({ kind }) });
      lastCheck = r;
      renderTotals(r);
      const missingTotal = r.missing + (r.episodes_missing || 0);
      $('#tmdb-check-out').innerHTML = !r.has_tmdb_key
        ? '<div class="msg show warn">Não há chave TMDB configurada no XUI One. Configure a chave TMDB nas configurações do XUI para poder corrigir.</div>'
        : missingTotal === 0
          ? `<div class="msg show ok">Tudo completo: nenhum ${kind === 'movie' ? 'filme' : 'item'} sem TMDB/capa/metadados.</div>`
          : `<div class="msg show ok">Verificação concluída — ${r.missing} ${label()}${kind === 'series' ? ` e ${r.episodes_missing || 0} episódios` : ''} com falta. Clique em Corrigir para completar pelo TMDB.</div>`;
      $('#tmdb-fix').disabled = !(r.has_tmdb_key && missingTotal > 0);
    } catch (e) { $('#tmdb-check-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#tmdb-fix').onclick = async () => {
    const missingTotal = lastCheck ? lastCheck.missing + (lastCheck.episodes_missing || 0) : 0;
    if (!confirm(`Corrigir ${missingTotal} itens com falta de TMDB/capa/metadados em ${label()}? Só o que está faltando é preenchido.`)) return;
    $('#tmdb-fix').disabled = true;
    $('#tmdb-check').disabled = true;
    $('#tmdb-out').innerHTML = '<p class="sub">Iniciando correção em segundo plano…</p>';
    try {
      const r = await api('/api/tools/tmdb/fix', { method: 'POST', body: JSON.stringify({ kind }) });
      $('#tmdb-out').innerHTML = '<p class="sub">Correção em andamento no servidor — pode fechar esta tela, ela continua rodando.</p>';
      poll(r.job_id);
    } catch (e) {
      $('#tmdb-fix').disabled = false;
      $('#tmdb-check').disabled = false;
      $('#tmdb-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
      resume();
    }
  };
  async function resume() {
    try {
      const jobs = await api('/api/jobs');
      const all = jobs.jobs || [];
      // Job rodando de qualquer tipo manda na tela: ao duplicar a aba
      // ou reabrir a ferramenta, ela abre já no tipo que está rodando
      // (antes abria em Filmes e parecia que a correção de séries
      // tinha parado).
      const running = all.find(j => (j.kind === 'tmdb-movie' || j.kind === 'tmdb-series') && j.status === 'running');
      if (running) {
        setKind(running.kind === 'tmdb-series' ? 'series' : 'movie');
        $('#tmdb-out').innerHTML = '<p class="sub">Correção em andamento no servidor — retomando o progresso. Pode fechar esta tela, ela continua rodando.</p>';
        poll(running.id);
        return;
      }
      const mine = all.filter(j => j.kind === 'tmdb-' + kind);
      if (mine.length && ['done', 'aborted', 'error'].includes(mine[0].status)) {
        const s = JSON.parse(mine[0].summary || '{}');
        $('#tmdb-progress').classList.add('show');
        const tot = s.total || 0, done = s.processed || 0;
        $('#tmdb-fill').style.width = (tot ? Math.round(done / tot * 100) : 0) + '%';
        $('#tmdb-meta').innerHTML = `<span><b>${done}</b> / ${tot} itens com falta</span><span><b>${s.corrected || 0}</b> corrigidos</span><span><b>${s.not_found || 0}</b> não encontrados</span>`;
        $('#tmdb-time').textContent = timeHtml(mine[0].started_at, done, tot, true);
        $('#tmdb-out').innerHTML = renderResult(mine[0], s);
      }
    } catch (e) { /* sem jobs ainda */ }
  }
  resume();
}

/* ---------------- Trocar links ---------------- */
async function vLinks() {
  const items = (await api('/api/items?limit=200')).items;
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Trocar links das fontes</h1>
    <p>Edite os links de um item — o 1º link é o <strong>principal</strong> e os demais são <strong>backup</strong> — ou troque um domínio em massa em todos os links.</p></div>
  <div class="tool-grid">
  <div class="tool-box"><h3>Links de um item</h3><p class="sub">Um link por linha, na ordem principal → backups.</p>
  <div class="field"><label>Item</label><select id="lk-id">${items.map(i => `<option value="${i.id}">${esc(i.name)}</option>`).join('')}</select></div>
  <div class="field"><label>Links (um por linha)</label><textarea id="lk-links" rows="4"></textarea></div>
  <div class="actions"><button class="btn primary" id="lk-go">Salvar links</button></div><div id="lk-out"></div></div>
  <div class="tool-box"><h3>Troca de domínio em massa</h3><p class="sub">Troca o domínio em todos os links que usam o domínio atual.</p>
  <div class="field"><label>Domínio atual</label><input id="dom-from" type="text" placeholder="fonte-antiga.com"></div>
  <div class="field"><label>Novo domínio</label><input id="dom-to" type="text" placeholder="fonte-nova.com"></div>
  <div class="actions"><button class="btn primary" id="dom-go">Trocar domínio em todos os links</button></div><div id="dom-out"></div></div>
  </div>`;
  const load = () => { const it = items.find(i => i.id === +$('#lk-id').value); $('#lk-links').value = (it?.source || []).join('\n'); };
  $('#lk-id').onchange = load; load();
  $('#lk-go').onclick = async () => { await api('/api/tools/links', { method: 'POST', body: JSON.stringify({ id: +$('#lk-id').value, links: $('#lk-links').value.split('\n').map(s => s.trim()).filter(Boolean) }) }); $('#lk-out').innerHTML = '<p>' + badge('salvo', 'ok') + '</p>'; };
  $('#dom-go').onclick = async () => { const r = await api('/api/tools/links/bulk-domain', { method: 'POST', body: JSON.stringify({ from_domain: $('#dom-from').value, to_domain: $('#dom-to').value }) }); $('#dom-out').innerHTML = `<p>${r.changed} itens alterados.</p>`; };
}

/* ---------------- Verificar links / apagar por domínio ---------------- */
/* Verificação somente leitura: testa cada link das fontes e lista o
   que está fora do ar (principal morto com backup vivo em destaque).
   Apagar por domínio: prévia + confirmação forte; modo seguro apaga
   só os links do domínio, mantendo item com outro link. */
async function vLinkCheck() {
  const KIND_LABEL = { channel: 'Canais', movie: 'Filmes', series: 'Séries (episódios)' };
  const SIT_LABEL = { ok: 'OK', principal_morto_backup_ok: 'principal morto, backup OK', morto: 'morto', erro: 'erro', lento: 'lento/timeout', sem_link: 'sem link' };
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Verificar links</h1>
    <p>Testa os links das fontes e entrega a lista do que está <strong>fora do ar</strong>, para trocar a fonte antes de o assinante reclamar. A verificação é <strong>somente leitura</strong> — nada é apagado nem alterado no XUI. Abaixo, o <strong>apagar por domínio</strong> para tirar uma fonte inteira de uma vez.</p></div>
  <div class="tool-grid">
  <div class="tool-box"><h3>Verificação de links mortos</h3>
    <p class="sub">Teste leve em cada link (só os primeiros bytes, sem baixar o arquivo). Canal com link principal morto mas backup vivo aparece em destaque. Em Séries são os episódios — pode demorar pelo volume; limite por categoria se quiser.</p>
    <div class="field"><label>Tipo</label><select id="lc-kind">
      <option value="channel">Canais</option><option value="movie">Filmes</option><option value="series">Séries (episódios)</option></select></div>
    <div class="field"><label>Categoria (opcional)</label><select id="lc-cat"><option value="">Todas as categorias</option></select></div>
    <div class="actions"><button class="btn primary" id="lc-start">Iniciar verificação</button>
    <button class="btn secondary hidden" id="lc-abort">Abortar</button></div>
    <div id="lc-out" style="margin-top:10px"></div>
    <div class="progress-wrap" id="lc-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="lc-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="lc-meta"></div><div class="progress-time" id="lc-time"></div></div>
    <div id="lc-totals" style="margin-top:12px"></div>
    <div class="log-box hidden" id="lc-log" style="height:220px;margin-top:12px"></div>
    <div id="lc-report" style="margin-top:12px"></div>
  </div>
  <div class="tool-box"><h3>Apagar por domínio</h3>
    <p class="sub">Fonte que não vai usar mais? Digite o domínio e apague tudo que começa com ele, sem apagar item por item. Primeiro verifique a prévia — nada é apagado nela.</p>
    <div class="field"><label>Tipo</label><select id="dm-kind">
      <option value="channel">Canais</option><option value="movie">Filmes</option><option value="series">Séries (episódios)</option></select></div>
    <div class="field"><label>Domínio ou começo do link</label><input id="dm-prefix" type="text" placeholder="fonte-antiga.com"></div>
    <div class="field"><label>Como apagar</label>
      <label class="select-all"><input type="radio" name="dm-mode" value="links" checked> Apagar só os links desse domínio — item com outro link (backup) continua valendo; item que ficar sem nenhum link é apagado</label>
      <label class="select-all"><input type="radio" name="dm-mode" value="items"> Apagar o item inteiro, mesmo tendo outro link</label></div>
    <div class="actions"><button class="btn secondary" id="dm-preview">Verificar</button>
    <button class="btn primary hidden" id="dm-copy">Copiar lista</button>
    <button class="btn danger hidden" id="dm-delete">Apagar</button></div>
    <div id="dm-out" style="margin-top:10px"></div>
  </div>
  </div>`;
  const fmtDur2 = sec => { sec = Math.max(0, Math.round(sec || 0)); const h = Math.floor(sec / 3600), m = Math.floor(sec % 3600 / 60), s = sec % 60; const p = n => String(n).padStart(2, '0'); return h > 0 ? `${h}:${p(m)}:${p(s)}` : `${p(m)}:${p(s)}`; };
  async function loadCats() {
    try {
      const r = await api('/api/tools/categories?kind=' + $('#lc-kind').value);
      $('#lc-cat').innerHTML = '<option value="">Todas as categorias</option>' +
        (r.categories || []).map(c => `<option value="${esc(c.name)}">${esc(c.name)} (${c.items})</option>`).join('');
    } catch (e) { /* sem categorias: segue com todas */ }
  }
  $('#lc-kind').onchange = loadCats;
  loadCats();

  function renderCheck(job) {
    const s = JSON.parse(job.summary || '{}');
    const c = s.counts || {};
    const tot = s.total || 0, done = s.processed || 0;
    const pct = tot ? Math.round(done / tot * 100) : 0;
    $('#lc-progress').classList.add('show');
    $('#lc-fill').style.width = pct + '%';
    $('#lc-meta').innerHTML = `<span><b>${done}</b> / ${tot} testados (${pct}%)</span><span><b>${c.ok || 0}</b> OK</span><span><b>${c.principal_morto_backup_ok || 0}</b> principal morto, backup OK</span><span><b>${c.morto || 0}</b> mortos</span><span><b>${c.erro || 0}</b> erro</span><span><b>${c.lento || 0}</b> lentos</span>`;
    if (job.started_at) {
      const el = (Date.now() - Date.parse(job.started_at)) / 1000;
      $('#lc-time').textContent = job.status === 'running'
        ? `⏱ ${fmtDur2(el)} decorridos` + (done > 0 && tot > done ? ` · ~${fmtDur2((tot - done) / (done / el))} para terminar` : '')
        : `⏱ Tempo total: ${fmtDur2(el)}`;
    }
    const lg = $('#lc-log');
    if (s.log && s.log.length) {
      lg.classList.remove('hidden');
      lg.innerHTML = s.log.slice(-30).reverse().map(e => `<div class="log-line"><span class="log-tag">${esc(e.action)}</span><span class="log-msg">${esc(e.name)} — ${esc(e.detail || '')}</span></div>`).join('');
    }
    if (job.status !== 'running') {
      $('#lc-abort').classList.add('hidden');
      $('#lc-start').disabled = false;
      $('#lc-totals').innerHTML = `<div class="totals">
        <div class="total"><div class="num">${done}</div><div class="lbl">testados</div></div>
        <div class="total"><div class="num green">${c.ok || 0}</div><div class="lbl">OK</div></div>
        <div class="total"><div class="num amber">${c.principal_morto_backup_ok || 0}</div><div class="lbl">principal morto, backup OK</div></div>
        <div class="total"><div class="num">${c.morto || 0}</div><div class="lbl">mortos</div></div>
        <div class="total"><div class="num">${(c.erro || 0) + (c.lento || 0) + (c.sem_link || 0)}</div><div class="lbl">erro/lento/sem link</div></div></div>`;
      const probs = s.problems || [];
      const byCat = {};
      probs.forEach(p => { (byCat[p.category] = byCat[p.category] || []).push(p); });
      $('#lc-report').innerHTML = (job.status === 'aborted' ? '<div class="msg show warn">Verificação abortada — resultado parcial abaixo.</div>' : '') +
        (probs.length ? Object.keys(byCat).sort().map(cat => `<h4 style="margin:12px 0 6px">${esc(cat)}</h4>` +
          byCat[cat].map(p => `<div class="epg-row"><div><div class="title">${esc(p.name)}</div>
            <div class="meta">${esc(SIT_LABEL[p.situation] || p.situation)} — ${p.links.map(l => esc(l.masked) + ' (' + esc(SIT_LABEL[l.status] || l.status) + ')').join('; ') || 'sem link'}</div></div></div>`).join('')).join('')
          : '<div class="msg show ok">Nenhum problema encontrado — todos os links testados responderam.</div>') +
        `<div class="actions" style="margin-top:12px"><button class="btn secondary" id="lc-copy">Copiar relatório</button><span class="sub" id="lc-copy-out"></span></div>`;
      const cp = $('#lc-copy');
      if (cp) cp.onclick = async () => {
        try { await navigator.clipboard.writeText(s.report_text || ''); $('#lc-copy-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#lc-copy-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
    }
  }
  function pollCheck(jobId) {
    if (window._lcTimer) { clearInterval(window._lcTimer); window._lcTimer = null; }
    $('#lc-abort').classList.remove('hidden');
    $('#lc-abort').onclick = async () => {
      if (!confirm('Abortar a verificação de links?')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#lc-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#lc-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderCheck(job);
        if (job.status !== 'running') { clearInterval(timer); window._lcTimer = null; }
      } catch (e) {
        if (++fails >= 5) { clearInterval(timer); window._lcTimer = null; $('#lc-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#lc-start').disabled = false; }
      }
    }, 2000);
    window._lcTimer = timer;
  }
  $('#lc-start').onclick = async () => {
    $('#lc-start').disabled = true;
    $('#lc-out').innerHTML = '<p class="sub">Iniciando verificação…</p>';
    $('#lc-report').innerHTML = ''; $('#lc-totals').innerHTML = '';
    try {
      const r = await api('/api/tools/linkcheck/start', { method: 'POST', body: JSON.stringify({ kind: $('#lc-kind').value, category: $('#lc-cat').value }) });
      $('#lc-out').innerHTML = `<p class="sub">Verificando ${esc(KIND_LABEL[$('#lc-kind').value])} em segundo plano — pode sair da tela e voltar.</p>`;
      pollCheck(r.job_id);
    } catch (e) { $('#lc-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#lc-start').disabled = false; }
  };
  // Retoma verificação em andamento (ou mostra a última) ao abrir a tela.
  try {
    const r = await api('/api/jobs');
    const job = (r.jobs || []).find(j => (j.kind || '').startsWith('linkcheck-'));
    if (job) {
      renderCheck(job);
      if (job.status === 'running') { $('#lc-start').disabled = true; $('#lc-out').innerHTML = '<p class="sub">Verificação em andamento — retomando o progresso…</p>'; pollCheck(job.id); }
    }
  } catch (e) { /* sem job anterior */ }

  /* ---- apagar por domínio ---- */
  let dmPreview = null;
  const dmMode = () => document.querySelector('input[name="dm-mode"]:checked').value;
  $('#dm-preview').onclick = async () => {
    dmPreview = null;
    $('#dm-delete').classList.add('hidden'); $('#dm-copy').classList.add('hidden');
    $('#dm-out').innerHTML = '<p class="sub">Verificando…</p>';
    try {
      const r = await api('/api/tools/linkcheck/domain/preview', { method: 'POST', body: JSON.stringify({ kind: $('#dm-kind').value, prefix: $('#dm-prefix').value.trim() }) });
      dmPreview = r;
      if (!r.items) { $('#dm-out').innerHTML = `<div class="msg show">Nenhum item de ${esc(KIND_LABEL[r.kind])} tem link começando com <b>${esc(r.prefix)}</b>. Nada seria apagado.</div>`; return; }
      $('#dm-out').innerHTML = `<div class="msg show warn"><b>${r.items}</b> itens têm <b>${r.links}</b> links começando com <b>${esc(r.prefix)}</b>. ` +
        `Apagando só os links: <b>${r.items_without_link_left}</b> itens ficariam sem link e seriam apagados, <b>${r.items_with_backup_left}</b> continuariam com outro link. ` +
        `Apagando o item inteiro: os <b>${r.items}</b> itens somem.</div>` +
        r.examples.map(e => `<div class="epg-row"><div><div class="title">${esc(e.name)}</div><div class="meta">${esc(e.category)} · ${esc(e.masked)} · ${e.matched_links} link(s) do domínio, ${e.kept_links} outro(s)</div></div></div>`).join('') +
        (r.items > r.examples.length ? `<p class="sub">… e mais ${r.items - r.examples.length} itens (copie a lista para ver todos).</p>` : '');
      $('#dm-delete').classList.remove('hidden'); $('#dm-copy').classList.remove('hidden');
    } catch (e) { $('#dm-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#dm-copy').onclick = async () => {
    if (!dmPreview) return;
    const text = `Itens com link de ${dmPreview.prefix} (${KIND_LABEL[dmPreview.kind]}):\n` + (dmPreview.names || []).join('\n');
    try { await navigator.clipboard.writeText(text); $('#dm-out').insertAdjacentHTML('beforeend', '<p class="sub">Lista copiada.</p>'); }
    catch (e) { $('#dm-out').insertAdjacentHTML('beforeend', '<p class="sub">Não foi possível copiar automaticamente.</p>'); }
  };
  $('#dm-delete').onclick = async () => {
    if (!dmPreview) return;
    const mode = dmMode();
    const what = mode === 'items'
      ? `apagar o ITEM INTEIRO de ${dmPreview.items} itens de ${KIND_LABEL[dmPreview.kind]} com link de ${dmPreview.prefix}, mesmo os que têm outro link`
      : `apagar ${dmPreview.links} links de ${dmPreview.prefix}: ${dmPreview.items_without_link_left} itens sem link restante serão apagados e ${dmPreview.items_with_backup_left} continuam com outro link`;
    if (!confirm(`Tem certeza? Isso vai ${what}. Não pode ser desfeito.`)) return;
    if (!confirm('Confirma de novo: apagar agora?')) return;
    $('#dm-delete').disabled = true;
    $('#dm-out').innerHTML = '<p class="sub">Apagando…</p>';
    try {
      const r = await api('/api/tools/linkcheck/domain/delete', { method: 'POST', body: JSON.stringify({ kind: $('#dm-kind').value, prefix: $('#dm-prefix').value.trim(), mode }) });
      dmPreview = null;
      $('#dm-delete').classList.add('hidden');
      $('#dm-out').innerHTML = `<div class="msg show ok">Pronto: <b>${r.links_removed}</b> links removidos, <b>${r.items_deleted}</b> itens apagados, <b>${r.items_kept}</b> itens mantidos com outro link.</div>` +
        `<div class="actions" style="margin-top:10px"><button class="btn secondary" id="dm-copy-report">Copiar relatório</button><span class="sub" id="dm-copy-report-out"></span></div>`;
      $('#dm-copy-report').onclick = async () => {
        try { await navigator.clipboard.writeText(r.report_text || ''); $('#dm-copy-report-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#dm-copy-report-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
    } catch (e) { $('#dm-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    $('#dm-delete').disabled = false;
  };
}

/* ---------------- Monitor de canais ---------------- */
/* Testa o link principal dos canais ao vivo em ciclos (a partir de
   1 minuto) e alerta no WhatsApp do dono do painel quando um canal
   cai (confirmado em checagem rápida no próprio ciclo), quando
   todas as fontes estão offline e quando volta. Com a troca
   automática ligada, o primeiro backup vivo assume. */
async function vMonitor() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Monitoramento</span>
    <h1>Monitor de canais</h1>
    <p>O monitor testa o <strong>link principal</strong> dos canais <strong>assistidos e online</strong> em ciclos e avisa no <strong>seu WhatsApp</strong> quando um canal cai. Canal que ninguém está assistindo e não está rodando no servidor fica fora: não testa, não alerta e não troca. Se um cliente clicar para assistir e o canal não startar, ele entra no monitoramento e o aviso sai. Quem falha ganha uma <strong>confirmação rápida segundos depois</strong>, dentro do próprio ciclo, para não trocar por uma falha passageira — a varredura é rápida e fatiada: canal confirmado caído já alerta e troca sem esperar a lista inteira terminar. Se <strong>todas as fontes</strong> de um canal estiverem offline, o aviso é outro, dizendo isso. Muitos canais caindo de uma vez chegam num <strong>resumo só</strong>, e o mesmo canal caído não gera alerta repetido. Com a <strong>troca automática</strong> ligada, o primeiro backup vivo assume como principal e o link morto vai para o fim da lista, sem ser apagado.</p></div>
  <div class="tool-box"><h3>Monitoramento</h3>
    <div id="mon-whats"></div>
    <label class="mv-opt mv-opt-master"><span>Monitor ligado</span><span class="mv-switch"><input type="checkbox" id="mon-enabled"><span class="mv-track"></span></span></label>
    <label class="mv-opt mv-opt-master" style="margin-top:10px"><span>Trocar para o backup automaticamente</span><span class="mv-switch"><input type="checkbox" id="mon-auto-swap"><span class="mv-track"></span></span></label>
    <p class="sub">Ligado: canal confirmado caído tem os backups testados e o primeiro backup vivo assume como principal. Sem backup vivo, só alerta. Desligado: o monitor só alerta, sem alterar canal nenhum.</p>
    <div class="field" style="margin-top:12px"><label>Quais canais monitorar</label><select id="mon-scope">
      <option value="assistidos_online">Só assistidos e online (recomendado)</option>
      <option value="todos">Todos os canais</option></select></div>
    <p class="sub" id="mon-scope-info">Assistido é o canal com cliente conectado agora; online é o canal rodando no servidor. Fora disso, o canal não é testado nem gera alerta.</p>
    <div class="field" style="margin-top:12px"><label>Verificar a cada</label><select id="mon-interval">
      <option value="1">1 minuto</option><option value="2">2 minutos</option>
      <option value="5">5 minutos</option><option value="10">10 minutos</option>
      <option value="20">20 minutos</option><option value="30">30 minutos</option>
      <option value="60">60 minutos</option></select></div>
    <p class="sub">A varredura roda em paralelo e em fatias, mostrando o andamento abaixo: canal confirmado caído já alerta e, com a troca ligada, o backup assume na hora, sem esperar todos os canais serem testados. Com muitos canais, o ciclo inteiro pode passar de 1 minuto — o tempo real do último ciclo aparece abaixo e o próximo só começa quando o anterior termina, sem empilhar.</p>
    <div class="actions">
      <button class="btn primary" id="mon-save">Salvar</button>
      <button class="btn secondary" id="mon-run">Verificar agora</button>
      <button class="btn secondary" id="mon-clear">Limpar logs</button>
    </div>
    <div id="mon-out" style="margin-top:10px"></div>
    <div id="mon-status" style="margin-top:12px"></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Canais caídos agora</h3>
    <div id="mon-down"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Quedas por fornecedor e canais que mais caíram</h3>
    <div class="field" style="max-width:260px"><label>Período</label><select id="mon-days">
      <option value="7">Últimos 7 dias</option><option value="30">Últimos 30 dias</option></select></div>
    <div id="mon-stats" style="margin-top:12px"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Histórico de alertas e trocas</h3>
    <div id="mon-history"><p class="sub">Carregando…</p></div>
  </div>`;
  const fmtWhen = iso => iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
  let timer = null;
  function render(r) {
    $('#mon-enabled').checked = !!r.config.enabled;
    $('#mon-auto-swap').checked = !!r.config.auto_swap;
    $('#mon-scope').value = r.config.scope || 'assistidos_online';
    const sc = r.scope_now || (r.scope && r.scope.mode !== 'todos' ? r.scope : null);
    $('#mon-scope-info').innerHTML = (r.config.scope === 'todos')
      ? 'Monitorando <strong>todos os canais</strong>, inclusive os que ninguém está assistindo.'
      : (sc ? `Agora: <strong>${sc.in_scope} de ${sc.total_all} canais</strong> no monitoramento (${sc.watched} assistido(s), ${sc.online} online). Assistido é o canal com cliente conectado agora; online é o canal rodando no servidor. Fora disso, o canal não é testado nem gera alerta.`
            : 'Assistido é o canal com cliente conectado agora; online é o canal rodando no servidor. Fora disso, o canal não é testado nem gera alerta.');
    if (r.stats) $('#mon-days').value = String(r.stats.days);
    $('#mon-interval').value = String(r.config.interval_min);
    $('#mon-whats').innerHTML = r.has_whatsapp
      ? '<div class="msg show ok">Os alertas vão para o WhatsApp da conta dona deste painel.</div>'
      : '<div class="msg show warn">Este painel não tem conta com WhatsApp vinculada: o monitor registra os alertas aqui na tela, mas não consegue enviar. Vincule o painel a uma conta com WhatsApp para receber os avisos.</div>';
    const s = r.last_summary;
    const pr = r.progress;
    const fmtDur = sec => sec == null ? '' : sec < 60 ? Math.round(sec) + 's' : Math.floor(sec / 60) + 'min ' + Math.round(sec % 60) + 's';
    const phaseLabel = { varredura: 'Varrendo os canais', confirmacao: 'Confirmando quem falhou', backups: 'Testando os backups', concluido: 'Concluído', interrompido: 'Ciclo interrompido', erro: 'Erro no ciclo' };
    const progressHtml = (r.running && pr)
      ? `<div style="margin:10px 0">
           <p class="sub"><strong>${phaseLabel[pr.phase] || 'Verificando'}: ${pr.done} de ${pr.total} canais testados (${pr.percent}%)</strong> · ${pr.ok} OK até agora · ${pr.down} caído(s)${pr.swapped ? ` · ${pr.swapped} trocaram p/ backup` : ''} · decorrido ${fmtDur(pr.elapsed_s)}${pr.eta_s ? ` · faltam ~${fmtDur(pr.eta_s)}` : ''}</p>
           <div class="progress-track"><div class="progress-fill" style="width:${pr.percent}%"></div></div>
         </div>`
      : (r.running ? '<p class="sub"><strong>Verificando os canais agora…</strong></p>' : '');
    $('#mon-status').innerHTML =
      progressHtml +
      (r.last_error ? `<div class="msg show err">Último ciclo com erro: ${esc(r.last_error)}</div>` : '') +
      (s ? `<div class="totals">
        <div class="total"><div class="num">${s.total}</div><div class="lbl">canais testados${s.total_all != null && s.total_all !== s.total ? ` de ${s.total_all}` : ''}</div></div>
        <div class="total"><div class="num green">${s.ok}</div><div class="lbl">OK</div></div>
        <div class="total"><div class="num">${s.down}</div><div class="lbl">caídos</div></div>
        <div class="total"><div class="num amber">${(s.all_offline || []).length}</div><div class="lbl">todas as fontes offline</div></div>
        <div class="total"><div class="num green">${(s.swapped || []).length}</div><div class="lbl">trocaram p/ backup</div></div></div>
        <p class="sub">Última verificação: ${fmtWhen(r.last_run_at)}${s.duration_s != null ? ` · o ciclo levou ${s.duration_s} segundos` : ''}${r.config.enabled ? ` · próxima em até ${r.config.interval_min} minuto(s)` : ' · monitor desligado'}${s.duration_s != null && r.config.enabled && s.duration_s > r.config.interval_min * 60 ? ' · a varredura demorou mais que o intervalo: o próximo ciclo começa quando o anterior termina, sem empilhar' : ''}</p>`
        : '<p class="sub">Nenhuma verificação ainda. Ligue o monitor e salve, ou clique em Verificar agora.</p>');
    const rows = (list, label) => list.map(c => `<div class="epg-row"><div>
      <div class="title">${esc(c.name)}${c.all_offline ? ' — 🚨 todas as fontes offline' : ''}</div>
      <div class="meta">${esc(c.category || 'Sem categoria')} · ${label} desde ${fmtWhen(c.since)}${c.all_offline ? ` · ${c.sources_total || 0} fonte(s), nenhuma responde` : ''} · ${esc(c.detail || '')}${c.masked ? ' · ' + esc(c.masked) : ''}</div></div></div>`).join('');
    $('#mon-down').innerHTML =
      (r.down.length ? rows(r.down, 'caído') : '<div class="msg show ok">Nenhum canal caído agora.</div>') +
      (r.suspect.length ? `<h4 style="margin:12px 0 6px">Suspeitos (aguardando confirmação)</h4>` + rows(r.suspect, 'suspeito') : '');
    const st = r.stats || { total_falls: 0, total_swaps: 0, total_all_offline: 0, by_domain: [], ranking: [], days: 30 };
    if (!st.total_falls && !st.total_swaps && !st.total_all_offline) {
      $('#mon-stats').innerHTML = `<div class="msg show warn">Ainda não há quedas confirmadas registradas nos últimos ${st.days} dias. Ligue o monitor e deixe ele rodar: o gráfico por fornecedor e o ranking aparecem aqui conforme o histórico cresce.</div>`;
    } else {
      const maxFalls = Math.max(1, ...st.by_domain.map(d => d.falls));
      const bars = st.by_domain.map(d => `<div class="mon-bar-row">
          <div class="mon-bar-label" title="${esc(d.domain)}">${esc(d.domain)}</div>
          <div class="mon-bar-track"><div class="mon-bar-fill" style="width:${Math.max(3, Math.round(d.falls / maxFalls * 100))}%"></div></div>
          <div class="mon-bar-value">${d.falls} queda(s)${d.all_offline ? ` · ${d.all_offline} todas-offline` : ''}${d.swaps ? ` · ${d.swaps} troca(s)` : ''} · ${d.channels} canal(is)</div>
        </div>`).join('');
      const rank = st.ranking.map((c, i) => `<div class="epg-row"><div>
          <div class="title">${i + 1}. ${esc(c.name)}</div>
          <div class="meta">${esc(c.domain || 'sem domínio')} · ${c.falls} queda(s)${c.all_offline ? ` · ${c.all_offline} vez(es) com todas as fontes offline` : ''}${c.swaps ? ` · ${c.swaps} troca(s) para o backup` : ''} · última em ${fmtWhen(c.last_at)}</div>
        </div></div>`).join('');
      $('#mon-stats').innerHTML =
        `<p class="sub">Últimos ${st.days} dias: <strong>${st.total_falls} queda(s) confirmada(s)</strong>, <strong>${st.total_all_offline || 0} vez(es) com todas as fontes offline</strong> e <strong>${st.total_swaps} troca(s) para o backup</strong>. O gráfico mostra o DNS/fornecedor do link que caiu — é a métrica para saber qual fonte está falhando.</p>
         <h4 style="margin:12px 0 8px">Quedas por DNS/fornecedor</h4>${bars}
         <h4 style="margin:16px 0 6px">Canais que mais caíram</h4>${rank}`;
    }
    $('#mon-history').innerHTML = r.history.length
      ? r.history.map(h => `<div class="epg-row"><div>
          <div class="title">${h.kind === 'swap' ? '🔄 Backup assumiu' : h.kind === 'all_offline' ? '🚨 Todas as fontes offline' : h.kind === 'down' ? '⚠️ Canal(is) caído(s)' : h.kind === 'source_back' ? '✅ Fonte de volta' : '✅ Canal(is) de volta'} — ${fmtWhen(h.at)}</div>
          <div class="meta">${esc((h.channels || []).join(', '))} · ${h.sent_whatsapp ? 'enviado no WhatsApp' : 'não enviado (sem WhatsApp vinculado)'}${h.kind === 'swap' && h.swaps ? '<br>' + h.swaps.map(w => `${esc(w.name)}: backup da posição ${w.from_position} virou principal (posição ${w.to_position}); link morto foi para a posição ${w.dead_to_position} de ${w.total_links}${w.domain ? ' · caiu: ' + esc(w.domain) : ''}${w.new_domain ? ' · assumiu: ' + esc(w.new_domain) : ''}`).join('<br>') : ''}</div>
        </div></div>`).join('')
      : '<p class="sub">Nenhum alerta ainda.</p>';
    $('#mon-run').disabled = !!r.running;
    $('#mon-clear').disabled = !!r.running;
    $('#mon-clear').title = r.running
      ? 'Aguarde o ciclo terminar para limpar os logs' : '';
  }
  async function load() {
    try {
      const r = await api('/api/tools/monitor?days=' + encodeURIComponent($('#mon-days').value));
      render(r);
      if (r.running && !timer) {
        timer = setInterval(load, 3000);
      } else if (!r.running && timer) {
        clearInterval(timer); timer = null;
      }
    } catch (e) { $('#mon-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#mon-save').onclick = async () => {
    try {
      const r = await api('/api/tools/monitor/config', { method: 'POST', body: JSON.stringify({ enabled: $('#mon-enabled').checked, interval_min: +$('#mon-interval').value, auto_swap: $('#mon-auto-swap').checked, scope: $('#mon-scope').value }) });
      $('#mon-out').innerHTML = `<div class="msg show ok">${r.config.enabled ? `Monitor ligado: verificando a cada ${r.config.interval_min} minuto(s) e alertando no seu WhatsApp${r.config.auto_swap ? ', com troca automática para o backup' : ''}.` : 'Monitor desligado.'}</div>`;
      load();
    } catch (e) { $('#mon-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#mon-run').onclick = async () => {
    $('#mon-run').disabled = true;
    try {
      await api('/api/tools/monitor/run', { method: 'POST', body: '{}' });
      $('#mon-out').innerHTML = '<p class="sub">Verificando os canais em segundo plano — pode sair da tela e voltar.</p>';
      load();
    } catch (e) { $('#mon-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#mon-run').disabled = false; }
  };
  $('#mon-clear').onclick = async () => {
    if (!confirm('Limpar os logs do monitor? Isso apaga o histórico de alertas e trocas, os canais caídos/suspeitos exibidos, o resumo da última verificação e o gráfico de quedas, deixando a tela limpa para começar do zero. A configuração do monitor não muda e nenhum canal é alterado.')) return;
    $('#mon-clear').disabled = true;
    try {
      await api('/api/tools/monitor/clear-logs', { method: 'POST', body: '{}' });
      $('#mon-out').innerHTML = '<div class="msg show ok">Logs limpos. A tela começa do zero na próxima verificação.</div>';
      load();
    } catch (e) { $('#mon-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#mon-clear').disabled = false; }
  };
  $('#mon-days').onchange = load;
  load();
}

/* ---------------- Canais mais assistidos ---------------- */
/* Audiência por canal ao vivo: coleta automática a cada 5 minutos
   (só contagem agregada por canal) e ranking Agora/Hoje/7/30 dias
   com pico, média quando assistido e horário de pico. */
async function vAudience() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Monitoramento</span>
    <h1>Canais mais assistidos</h1>
    <p>Quais canais têm <strong>mais gente assistindo</strong> no seu servidor. A coleta é <strong>automática, a cada 5 minutos</strong>, só com a contagem de espectadores por canal — nenhum dado de cliente aparece aqui. O histórico <strong>cresce com o tempo</strong>: o modo <strong>Agora</strong> já mostra o movimento do momento, e os rankings de <strong>Hoje, 7 e 30 dias</strong> vão ficando completos conforme as coletas acumulam. É a tela para saber o que não pode cair de jeito nenhum e onde vale investir.</p></div>
  <div class="tool-box"><h3>Audiência</h3>
    <div class="field" style="max-width:280px"><label>Período</label><select id="aud-period">
      <option value="now">Agora</option>
      <option value="today" selected>Hoje</option>
      <option value="7d">Últimos 7 dias</option>
      <option value="30d">Últimos 30 dias</option></select></div>
    <div id="aud-out" style="margin-top:12px"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3 id="aud-chart-title">Pico de espectadores por hora</h3>
    <div id="aud-chart"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Ranking de canais</h3>
    <div id="aud-ranking"><p class="sub">Carregando…</p></div>
  </div>`;
  const fmtWhen = iso => iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
  const periodLabel = { now: 'agora', today: 'hoje', '7d': 'nos últimos 7 dias', '30d': 'nos últimos 30 dias' };
  function render(r) {
    const period = r.period;
    $('#aud-out').innerHTML = `
      <div class="totals" style="grid-template-columns:repeat(auto-fit,minmax(150px,1fr))">
        <div class="total"><div class="num">${r.total_now}</div><div class="lbl">clientes assistindo agora</div></div>
        <div class="total"><div class="num green">${r.channels_now}</div><div class="lbl">canais com audiência agora</div></div>
        <div class="total"><div class="num blue">${r.ranking.length ? r.ranking[0].peak : 0}</div><div class="lbl">maior pico ${periodLabel[period]}</div></div>
      </div>
      <p class="sub">${r.collecting_since ? `Coleta automática a cada 5 minutos desde ${fmtWhen(r.collecting_since)}${r.last_sample_at ? ` · última coleta ${fmtWhen(r.last_sample_at)}` : ''}.` : 'A coleta automática começou agora: a primeira amostra entra em até 5 minutos.'}${r.now_source === 'sample' ? ' O número de agora veio da última coleta (leitura ao vivo indisponível neste momento).' : ''}</p>`;
    $('#aud-chart-title').textContent = period === 'today'
      ? 'Pico de espectadores por hora (hoje)'
      : period === 'now' ? 'Movimento agora'
      : `Pico de espectadores por dia (${periodLabel[period]})`;
    if (period === 'now') {
      $('#aud-chart').innerHTML = '<p class="sub">No modo Agora o ranking abaixo é o movimento do momento. Escolha Hoje, 7 ou 30 dias para ver o gráfico do período.</p>';
    } else if (!r.chart.length || r.chart.every(c => !c.viewers)) {
      $('#aud-chart').innerHTML = `<div class="msg show warn">Ainda não há audiência registrada ${periodLabel[period]}. A coleta roda sozinha a cada 5 minutos: volte em alguns minutos que o gráfico começa a aparecer.</div>`;
    } else {
      const max = Math.max(1, ...r.chart.map(c => c.viewers));
      $('#aud-chart').innerHTML = r.chart.map(c => `<div class="mon-bar-row">
          <div class="mon-bar-label">${esc(c.label)}</div>
          <div class="mon-bar-track"><div class="mon-bar-fill" style="width:${c.viewers ? Math.max(3, Math.round(c.viewers / max * 100)) : 0}%"></div></div>
          <div class="mon-bar-value">${c.viewers} espectador(es) no pico</div>
        </div>`).join('');
    }
    if (!r.ranking.length) {
      $('#aud-ranking').innerHTML = period === 'now'
        ? '<div class="msg show warn">Nenhum cliente assistindo a canal ao vivo neste momento. Assim que alguém entrar num canal, ele aparece aqui.</div>'
        : `<div class="msg show warn">Ainda não há dados ${periodLabel[period]}. A coleta começou agora e roda a cada 5 minutos: volte em alguns minutos para ver os primeiros canais, e em algumas horas o ranking do dia já mostra o movimento real.</div>`;
      return;
    }
    $('#aud-ranking').innerHTML = r.ranking.map((c, i) => `<div class="epg-row"><div>
        <div class="title">${i + 1}. ${esc(c.name || 'Canal sem nome')}</div>
        <div class="meta">${esc(c.category || 'Sem categoria')} · <strong>${c.now} assistindo agora</strong>${period === 'now' ? '' : ` · pico de ${c.peak} ${periodLabel[period]} (em ${fmtWhen(c.peak_at)}) · média de ${String(c.average).replace('.', ',')} quando assistido`}</div>
      </div></div>`).join('');
  }
  async function load() {
    try {
      const r = await api('/api/tools/audience?period=' + encodeURIComponent($('#aud-period').value));
      render(r);
    } catch (e) { $('#aud-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#aud-period').onchange = load;
  load();
}

/* ---------------- Qualidade das fontes ---------------- */
/* Ranking dos fornecedores (domínio do link principal) da melhor
   para a pior fonte: canais atendidos, quedas, canais afetados,
   disponibilidade medida pelo monitor e selo de qualidade. */
async function vSourceQuality() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Monitoramento</span>
    <h1>Qualidade das fontes</h1>
    <p>O ranking dos <strong>fornecedores dos seus canais</strong>, do mais estável ao que mais cai — é a tela para saber <strong>qual fonte vale o que você paga por ela</strong>. Só aparece o <strong>domínio</strong> da fonte, nunca o link com usuário e senha. As <strong>quedas</strong> vêm do histórico do Monitor de canais, e a <strong>disponibilidade</strong> é medida de verdade: percentual de verificações do monitor que responderam OK. Enquanto uma fonte não junta verificações suficientes, ela fica como <strong>coletando</strong>, sem número chutado. Mantenha o <strong>monitor ligado</strong> para os números crescerem.</p></div>
  <div class="tool-box"><h3>Fontes acompanhadas</h3>
    <div class="field" style="max-width:280px"><label>Período</label><select id="sq-days">
      <option value="7">Últimos 7 dias</option>
      <option value="30" selected>Últimos 30 dias</option></select></div>
    <div id="sq-out" style="margin-top:12px"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Quedas por dia</h3>
    <div id="sq-chart"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Ranking das fontes (melhor para pior)</h3>
    <div id="sq-ranking"><p class="sub">Carregando…</p></div>
    <p class="sub" style="margin-top:10px">Selo pela disponibilidade medida no período: <strong>Excelente</strong> 99,5% ou mais · <strong>Boa</strong> 98% ou mais · <strong>Instável</strong> 95% ou mais · <strong>Ruim</strong> abaixo de 95% · <strong>Coletando</strong> ainda sem verificações suficientes. Canais atendidos são os canais no monitoramento cujo link principal é daquela fonte.</p>
  </div>`;
  const fmtWhen = iso => iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
  const fmtPct = v => v == null ? 'coletando' : String(v).replace('.', ',') + '%';
  const sealTag = seal => seal === 'Excelente' || seal === 'Boa'
    ? `<span class="tag new">${esc(seal)}</span>`
    : seal === 'Instável' ? `<span class="tag diff">${esc(seal)}</span>`
    : seal === 'Ruim' ? `<span class="tag off">${esc(seal)}</span>`
    : `<span class="tag same">${esc(seal)}</span>`;
  function render(r) {
    if (!r.has_data) {
      $('#sq-out').innerHTML = `<div class="msg show warn">Ainda não há dados de qualidade das fontes. ${r.monitor_enabled ? 'O monitor está ligado: deixe ele rodar alguns ciclos que as fontes aparecem aqui com quedas e disponibilidade.' : 'Ligue o <strong>Monitor de canais</strong> em Monitoramento e deixe ele rodar: é ele quem testa os links e alimenta este ranking.'}</div>`;
      $('#sq-chart').innerHTML = '<p class="sub">Sem quedas registradas no período.</p>';
      $('#sq-ranking').innerHTML = '<p class="sub">Nenhuma fonte acompanhada ainda.</p>';
      return;
    }
    $('#sq-out').innerHTML = `
      <div class="totals" style="grid-template-columns:repeat(auto-fit,minmax(170px,1fr))">
        <div class="total"><div class="num">${r.sources_total}</div><div class="lbl">fontes acompanhadas</div></div>
        <div class="total"><div class="num green" style="font-size:17px;word-break:break-all">${esc(r.most_stable ? r.most_stable.domain : '—')}</div><div class="lbl">fonte mais estável${r.most_stable && r.most_stable.availability != null ? ' · ' + fmtPct(r.most_stable.availability) : ''}</div></div>
        <div class="total"><div class="num" style="font-size:17px;word-break:break-all">${esc(r.most_falls ? r.most_falls.domain : '—')}</div><div class="lbl">${r.most_falls ? 'fonte que mais caiu · ' + r.most_falls.falls + ' queda(s)' : 'nenhuma queda no período'}</div></div>
        <div class="total"><div class="num amber">${r.total_falls}</div><div class="lbl">quedas no período</div></div>
      </div>
      <p class="sub">${r.monitor_enabled ? 'Monitor de canais ligado, alimentando este ranking a cada ciclo.' : '⚠️ O Monitor de canais está <strong>desligado</strong>: os números param de crescer até você ligar de novo.'}${r.collecting_since ? ` Medição de disponibilidade desde ${fmtWhen(r.collecting_since)}.` : ''}</p>`;
    const maxFalls = Math.max(1, ...r.chart.map(c => c.falls));
    $('#sq-chart').innerHTML = r.total_falls
      ? r.chart.map(c => `<div class="mon-bar-row">
          <div class="mon-bar-label">${esc(c.label)}</div>
          <div class="mon-bar-track"><div class="mon-bar-fill" style="width:${c.falls ? Math.max(3, Math.round(c.falls / maxFalls * 100)) : 0}%"></div></div>
          <div class="mon-bar-value">${c.falls} queda(s)${c.worst_falls ? ` · ${c.worst_falls} da pior fonte (${esc(c.worst_domain)})` : ''}</div>
        </div>`).join('')
      : '<div class="msg show ok">Nenhuma queda registrada no período. 🎉</div>';
    $('#sq-ranking').innerHTML = r.ranking.map((s, i) => `<div class="epg-row"><div>
        <div class="title">${i + 1}. ${esc(s.domain)} ${sealTag(s.seal)}</div>
        <div class="meta"><strong>Disponibilidade ${fmtPct(s.availability)}</strong>${s.availability == null ? ` (${s.checks} de ${r.min_checks} verificações mínimas)` : ` em ${s.checks} verificações`} · ${s.channels_is_minimum ? 'pelo menos ' : ''}${s.channels} canal(is) atendido(s) · ${s.falls} queda(s) · ${s.affected_channels} canal(is) afetado(s)${s.all_offline ? ` · ${s.all_offline} vez(es) com todas as fontes offline` : ''}${s.swaps ? ` · ${s.swaps} troca(s) para o backup` : ''} · última queda: ${s.last_fall_at ? fmtWhen(s.last_fall_at) : 'nenhuma no período'}</div>
      </div></div>`).join('');
  }
  async function load() {
    try {
      const r = await api('/api/tools/source-quality?days=' + encodeURIComponent($('#sq-days').value));
      render(r);
    } catch (e) { $('#sq-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#sq-days').onchange = load;
  load();
}

/* ---------------- Alertas de servidor e load balancer ---------------- */
async function vServerAlerts() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Monitoramento</span>
    <h1>Alertas de servidor</h1>
    <p>O painel vigia o <strong>servidor principal e os load balancers</strong> do seu XUI e avisa no <strong>seu WhatsApp</strong> se uma máquina ficar sem responder, parar de mandar leitura ou passar do limite de <strong>CPU, memória ou disco</strong>. O problema só vira alerta depois de <strong>confirmado em verificações seguidas</strong>, para não alertar por pico passageiro. O mesmo problema não gera alerta repetido, e quando normalizar você também é avisado.</p></div>
  <div class="tool-box"><h3>Alertas</h3>
    <div id="sa-whats"></div>
    <label class="mv-opt mv-opt-master"><span>Alertas ligados</span><span class="mv-switch"><input type="checkbox" id="sa-enabled"><span class="mv-track"></span></span></label>
    <div class="field" style="margin-top:12px"><label>Verificar a cada</label><select id="sa-interval">
      <option value="1">1 minuto</option><option value="2">2 minutos</option>
      <option value="5">5 minutos</option><option value="10">10 minutos</option>
      <option value="20">20 minutos</option><option value="30">30 minutos</option>
      <option value="60">60 minutos</option></select></div>
    <div style="display:grid;grid-template-columns:repeat(auto-fit,minmax(150px,1fr));gap:12px;margin-top:12px">
      <div class="field"><label>Limite de CPU (%)</label><input type="number" id="sa-cpu" min="50" max="99"></div>
      <div class="field"><label>Limite de memória (%)</label><input type="number" id="sa-mem" min="50" max="99"></div>
      <div class="field"><label>Limite de disco (%)</label><input type="number" id="sa-disk" min="50" max="99"></div>
    </div>
    <p class="sub">Disco só é vigiado quando o XUI entrega o uso do disco; se não vier na leitura, a tela mostra que não veio em vez de chutar um número.</p>
    <div class="actions">
      <button class="btn primary" id="sa-save">Salvar</button>
      <button class="btn secondary" id="sa-run">Verificar agora</button>
    </div>
    <div id="sa-out" style="margin-top:10px"></div>
    <div id="sa-status" style="margin-top:12px"></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Servidores na última verificação</h3>
    <div id="sa-servers"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Histórico de alertas</h3>
    <div id="sa-history"><p class="sub">Carregando…</p></div>
  </div>`;
  const fmtWhen = iso => iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
  const fmtPct = v => v == null ? 'não veio do XUI' : (+v).toFixed(0) + '%';
  let timer = null;
  function render(r) {
    $('#sa-enabled').checked = !!r.config.enabled;
    $('#sa-interval').value = String(r.config.interval_min);
    $('#sa-cpu').value = r.config.cpu_limit;
    $('#sa-mem').value = r.config.mem_limit;
    $('#sa-disk').value = r.config.disk_limit;
    $('#sa-whats').innerHTML = r.has_whatsapp
      ? '<div class="msg show ok">Os alertas vão para o WhatsApp da conta dona deste painel.</div>'
      : '<div class="msg show warn">Este painel não tem conta com WhatsApp vinculada: os alertas ficam registrados aqui na tela, mas não conseguem ser enviados. Vincule o painel a uma conta com WhatsApp para receber os avisos.</div>';
    const s = r.last_summary;
    $('#sa-status').innerHTML =
      (r.running ? '<p class="sub"><strong>Verificando os servidores agora…</strong></p>' : '') +
      (r.last_error ? `<div class="msg show err">Última verificação com erro: ${esc(r.last_error)}</div>` : '') +
      (s ? `<p class="sub">Última verificação: ${fmtWhen(r.last_run_at)} · ${s.servers} servidor(es) · ${s.active_problems} problema(s) ativo(s)${s.suspect ? ` · ${s.suspect} suspeito(s) aguardando confirmação` : ''}${r.config.enabled ? ` · próxima em até ${r.config.interval_min} minuto(s)` : ' · alertas desligados'}</p>`
        : '<p class="sub">Nenhuma verificação ainda. Ligue os alertas e salve, ou clique em Verificar agora.</p>');
    $('#sa-servers').innerHTML = r.servers.length
      ? r.servers.map(x => {
          const probs = Object.values(x.problems || {});
          const active = probs.filter(p => p.active);
          const suspect = probs.filter(p => !p.active);
          return `<div class="epg-row"><div>
            <div class="title">${esc(x.name)} ${x.is_main ? '<span class="tag info">principal</span>' : '<span class="tag same">proxy / LB</span>'} ${x.status == 1 ? badge('online', 'ok') : badge('offline', 'err')}</div>
            <div class="meta">CPU ${fmtPct(x.cpu)} · memória ${fmtPct(x.mem_percent)} · disco ${fmtPct(x.disk_percent)} · clientes ${x.live_clients ?? '—'} · canais rodando ${x.running_streams ?? '—'}${x.stats_time ? ' · leitura do XUI de ' + fmtWhen(x.stats_time) : ' · sem leitura do XUI'}
            ${active.length ? '<br>⚠️ ' + active.map(p => esc(p.detail)).join(' · ') + ' (alerta já enviado)' : ''}
            ${suspect.length ? '<br>Suspeito, aguardando confirmação: ' + suspect.map(p => esc(p.detail)).join(' · ') : ''}
            ${!probs.length ? '<br>Sem problema na última verificação.' : ''}</div>
          </div></div>`;
        }).join('')
      : '<p class="sub">Nenhum servidor lido ainda. Ligue os alertas ou clique em Verificar agora.</p>';
    $('#sa-history').innerHTML = r.history.length
      ? r.history.map(h => `<div class="epg-row"><div>
          <div class="title">${h.kind === 'problem' ? '⚠️ Problema em servidor' : '✅ Servidor normalizado'} — ${fmtWhen(h.at)}</div>
          <div class="meta">${(h.items || []).map(i => esc(i.name) + ' — ' + esc(i.detail)).join('<br>')} · ${h.sent_whatsapp ? 'enviado no WhatsApp' : 'não enviado (sem WhatsApp vinculado)'}</div>
        </div></div>`).join('')
      : '<p class="sub">Nenhum alerta ainda.</p>';
    $('#sa-run').disabled = !!r.running;
  }
  async function load() {
    try {
      const r = await api('/api/tools/server-alerts');
      render(r);
      if (r.running && !timer) timer = setInterval(load, 3000);
      else if (!r.running && timer) { clearInterval(timer); timer = null; }
    } catch (e) { $('#sa-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#sa-save').onclick = async () => {
    try {
      const r = await api('/api/tools/server-alerts/config', { method: 'POST', body: JSON.stringify({ enabled: $('#sa-enabled').checked, interval_min: +$('#sa-interval').value, cpu_limit: +$('#sa-cpu').value, mem_limit: +$('#sa-mem').value, disk_limit: +$('#sa-disk').value }) });
      $('#sa-out').innerHTML = `<div class="msg show ok">${r.config.enabled ? `Alertas ligados: verificando a cada ${r.config.interval_min} minuto(s), CPU ${r.config.cpu_limit}%, memória ${r.config.mem_limit}%, disco ${r.config.disk_limit}%.` : 'Alertas desligados.'}</div>`;
      load();
    } catch (e) { $('#sa-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#sa-run').onclick = async () => {
    $('#sa-run').disabled = true;
    try {
      await api('/api/tools/server-alerts/run', { method: 'POST', body: '{}' });
      $('#sa-out').innerHTML = '<p class="sub">Verificando os servidores em segundo plano — pode sair da tela e voltar.</p>';
      load();
    } catch (e) { $('#sa-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#sa-run').disabled = false; }
  };
  load();
}

/* ---------------- Mover canais ---------------- */
async function vMoverCanais() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Mover canais</h1>
    <p>Muda em massa em qual servidor os canais rodam, direto no banco, sem travar igual à interface do XUI. Selecione uma categoria inteira, canais escolhidos dentro dela ou tudo, escolha o servidor de destino e confira a prévia antes de aplicar.</p></div>
  <div class="tool-box"><h3>Servidor de destino</h3>
    <p class="sub">Mover deixa o canal rodando <strong>exatamente nos servidores marcados aqui</strong> (um ou vários): vínculo em servidor fora do destino sai e o que falta no destino entra, preservando o ON DEMAND de cada canal. Link, nome, categoria e buquê não mudam. Canal que já está no destino é pulado, e canal sem servidor ganha vínculo no destino.</p>
    <div class="check-grid" id="mv-servers"><p class="sub">Lendo os servidores…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Opções dos canais (igual ao XUI)</h3>
    <p class="sub">Opcional. Com <strong>Aplicar opções</strong> desligado, só move e não mexe em nenhuma opção. Ligando, valem as chavinhas abaixo em todos os canais selecionados, inclusive nos que já estão no destino. <strong>Direct Source</strong> ligado joga o canal direto e desativa todas as outras opções. <strong>Restart on Edit</strong> restarta os canais ao terminar de aplicar, para quando o <strong>ON DEMAND</strong> está desligado (canal on demand só roda no clique do cliente, não tem processo para restartar). O restart encerra o processo do canal no servidor de destino via SSH e o monitor do XUI sobe de novo — precisa da chave do painel instalada pelo comando de conexão automática na tela Conexão.</p>
    <div id="mv-ssh-warn"></div>
    <label class="mv-opt mv-opt-master"><span>Aplicar opções</span><span class="mv-switch"><input type="checkbox" id="mv-apply-options"><span class="mv-track"></span></span></label>
    <div class="mv-options-grid" id="mv-options"><p class="sub">Lendo as opções…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Canais por categoria</h3>
    <div class="cover-toolbar">
      <input class="search" id="mv-search" type="search" placeholder="Buscar categoria ou canal…">
      <label class="select-all"><input type="checkbox" id="mv-all"> Selecionar tudo</label>
      <button class="btn secondary" id="mv-clear">Limpar seleção</button>
      <span class="cover-count" id="mv-count"></span>
    </div>
    <div id="mv-cats"><p class="sub">Lendo os canais do XUI…</p></div>
    <div class="actions">
      <button class="btn secondary" id="mv-preview">Verificar prévia</button>
      <button class="btn hidden" id="mv-apply">Mover canais</button>
      <button class="btn secondary hidden" id="mv-abort">Abortar</button>
    </div>
    <div id="mv-out" style="margin-top:10px"></div>
    <div class="progress-wrap" id="mv-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="mv-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="mv-meta"></div></div>
    <div id="mv-report" style="margin-top:12px"></div>
  </div>`;

  let data = null;
  let preview = null;
  const sel = { all: false, cats: new Set(), channels: new Set(), excluded: new Set() };
  const dest = new Set();
  const optState = { on_demand: 1 };
  let applyOptions = false;
  const openCats = new Set();
  const serverName = id => (data.servers.find(s => s.id === id) || {}).name || ('Servidor ' + id);
  const catName = id => (data.categories.find(c => c.id === id) || {}).name || 'Sem categoria';
  const covered = ch => sel.all || sel.channels.has(ch.id) || ch.category_ids.some(c => sel.cats.has(c));
  const isSelected = ch => covered(ch) && !sel.excluded.has(ch.id);
  const selectedCount = () => data.channels.filter(isSelected).length;

  function invalidate() {
    preview = null;
    $('#mv-apply').classList.add('hidden');
    $('#mv-out').innerHTML = '';
    $('#mv-count').innerHTML = '<b>' + selectedCount() + '</b> de ' + data.total_channels + ' canais selecionados';
    $('#mv-all').checked = sel.all;
  }

  function channelRow(ch) {
    const servers = ch.server_ids.length ? ch.server_ids.map(serverName).join(', ') : 'sem servidor';
    return '<label class="mv-channel"><input type="checkbox" data-mv-channel="' + ch.id + '"' + (isSelected(ch) ? ' checked' : '') + '><span class="nm">' + esc(ch.name) + '</span><span class="sv">' + esc(servers) + '</span></label>';
  }

  function renderCats() {
    const q = ($('#mv-search').value || '').trim().toLowerCase();
    const cats = data.categories.filter(c => !q || c.name.toLowerCase().includes(q)
      || data.channels.some(ch => ch.category_ids.includes(c.id) && ch.name.toLowerCase().includes(q)));
    if (!cats.length) { $('#mv-cats').innerHTML = '<p class="sub">Nenhuma categoria ou canal encontrado nessa busca.</p>'; return; }
    $('#mv-cats').innerHTML = cats.map(c => {
      const members = data.channels.filter(ch => ch.category_ids.includes(c.id));
      const selectedInCat = members.filter(isSelected).length;
      const allInCat = members.length > 0 && selectedInCat === members.length;
      const summary = c.servers.map(s => esc(s.name) + ': ' + s.count).join(' · ')
        + (c.without_server ? (c.servers.length ? ' · ' : '') + 'sem servidor: ' + c.without_server : '');
      let channelsHtml = '';
      if (openCats.has(c.id)) {
        const visible = q && !c.name.toLowerCase().includes(q)
          ? members.filter(ch => ch.name.toLowerCase().includes(q)) : members;
        channelsHtml = '<div class="mv-channels">' + visible.slice(0, 500).map(channelRow).join('')
          + (visible.length > 500 ? '<p class="sub">Mostrando 500 de ' + visible.length + ' canais — use a busca ou marque a categoria inteira.</p>' : '')
          + '</div>';
      }
      return '<div class="mv-cat"><div class="mv-cat-head">'
        + '<input type="checkbox" data-mv-cat="' + c.id + '"' + (allInCat ? ' checked' : '') + (selectedInCat > 0 && !allInCat ? ' data-indeterminate="1"' : '') + '>'
        + '<div><div class="mv-cat-name">' + esc(c.name) + ' <span class="mv-cat-meta">(' + c.count + ' canais' + (selectedInCat ? ', ' + selectedInCat + ' selecionados' : '') + ')</span></div>'
        + '<div class="mv-cat-meta">Hoje: ' + (summary || '—') + '</div></div>'
        + '<button class="btn secondary" data-mv-open="' + c.id + '">' + (openCats.has(c.id) ? 'Fechar' : 'Abrir canais') + '</button>'
        + '</div>' + channelsHtml + '</div>';
    }).join('');
    document.querySelectorAll('[data-indeterminate]').forEach(el => { el.indeterminate = true; });
    document.querySelectorAll('[data-mv-cat]').forEach(el => el.addEventListener('change', () => toggleCat(Number(el.dataset.mvCat), el.checked)));
    document.querySelectorAll('[data-mv-open]').forEach(el => el.addEventListener('click', () => {
      const id = Number(el.dataset.mvOpen);
      if (openCats.has(id)) openCats.delete(id); else openCats.add(id);
      renderCats();
    }));
    document.querySelectorAll('[data-mv-channel]').forEach(el => el.addEventListener('change', () => toggleChannel(Number(el.dataset.mvChannel), el.checked)));
  }

  function toggleCat(catId, checked) {
    if (checked) {
      sel.cats.add(catId);
      data.channels.filter(ch => ch.category_ids.includes(catId)).forEach(ch => sel.excluded.delete(ch.id));
    } else {
      if (sel.all) {
        // Desmarcar uma categoria do "tudo": vira seleção das outras.
        sel.all = false;
        data.categories.forEach(c => { if (c.id !== catId) sel.cats.add(c.id); });
      }
      sel.cats.delete(catId);
      data.channels.filter(ch => ch.category_ids.includes(catId)).forEach(ch => sel.channels.delete(ch.id));
    }
    invalidate(); renderCats();
  }

  function toggleChannel(channelId, checked) {
    const ch = data.channels.find(c => c.id === channelId);
    if (checked) {
      sel.excluded.delete(channelId);
      if (!covered(ch)) sel.channels.add(channelId);
    } else {
      sel.channels.delete(channelId);
      if (covered(ch)) sel.excluded.add(channelId);
    }
    invalidate(); renderCats();
  }

  function selectionPayload() {
    return { all: sel.all, category_ids: [...sel.cats], channel_ids: [...sel.channels], excluded_channel_ids: [...sel.excluded] };
  }

  function renderJob(job) {
    const s = JSON.parse(job.summary || '{}');
    const tot = s.total || 0, done = s.processed || 0;
    const pct = tot ? Math.round(done / tot * 100) : (job.status === 'running' ? 0 : 100);
    $('#mv-progress').classList.add('show');
    $('#mv-fill').style.width = pct + '%';
    $('#mv-meta').innerHTML = '<span><b>' + done + '</b> / ' + tot + ' canais (' + pct + '%)</span><span><b>' + (s.moved || 0) + '</b> movidos</span><span><b>' + (s.skipped || 0) + '</b> já estavam no destino</span>';
    if (job.status !== 'running') {
      $('#mv-abort').classList.add('hidden');
      $('#mv-apply').disabled = false;
      const destNames = (s.destination || []).map(d => d.name).join(', ');
      $('#mv-report').innerHTML = (job.status === 'aborted' ? '<div class="msg show warn">Mover canais abortado — o que já foi movido fica como está.</div>' : '')
        + '<div class="msg show ' + (job.status === 'error' ? 'err' : 'ok') + '">Pronto: <b>' + (s.moved || 0) + '</b> canais movidos para <b>' + esc(destNames) + '</b>, <b>' + (s.skipped || 0) + '</b> já estavam no destino, <b>' + (s.created_link || 0) + '</b> ganharam vínculo.'
        + (s.restart && s.restart.requested ? (s.restart.error ? '<br><b>Restart on Edit não executado:</b> ' + esc(s.restart.error) : '<br><b>Restart on Edit:</b> ' + (s.restart.restarted || 0) + ' processo(s) encerrado(s) em ' + esc((s.restart.servers || []).join(', ') || '—') + ', ' + (s.restart.without_process || 0) + ' sem processo rodando.') : '')
        + '</div>'
        + '<div class="actions" style="margin-top:10px"><button class="btn secondary" id="mv-copy-report">Copiar relatório</button><span class="sub" id="mv-copy-out"></span></div>';
      const cp = $('#mv-copy-report');
      if (cp) cp.onclick = async () => {
        try { await navigator.clipboard.writeText(s.report_text || ''); $('#mv-copy-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#mv-copy-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
      loadOverview(false);
    }
  }

  function pollJob(jobId) {
    if (window._mvTimer) { clearInterval(window._mvTimer); window._mvTimer = null; }
    $('#mv-abort').classList.remove('hidden');
    $('#mv-abort').onclick = async () => {
      if (!confirm('Abortar o mover canais? Os canais já movidos ficam no destino.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#mv-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#mv-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderJob(job);
        if (job.status !== 'running') { clearInterval(timer); window._mvTimer = null; }
      } catch (e) {
        if (++fails >= 5) { clearInterval(timer); window._mvTimer = null; $('#mv-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
      }
    }, 2000);
    window._mvTimer = timer;
  }


  function optionsPayload() {
    if (!applyOptions) return {};
    if (optState.direct_source === 1) return { direct_source: 1 };
    const out = {};
    (data.options || []).forEach(o => { out[o.key] = optState[o.key] === 1 ? 1 : 0; });
    if (out.on_demand === 1) out.restart_on_edit = 0;
    return out;
  }

  function renderOptions() {
    const directOn = applyOptions && optState.direct_source === 1;
    const restartDim = optState.on_demand === 1;
    $('#mv-options').innerHTML = (data.options || []).map(o => {
      const dimmed = !applyOptions || (directOn && o.key !== 'direct_source')
        || (o.key === 'restart_on_edit' && restartDim);
      return '<label class="mv-opt' + (dimmed ? ' mv-opt-dim' : '') + '"><span>' + esc(o.label) + '</span>'
        + '<span class="mv-switch"><input type="checkbox" data-mv-option="' + o.key + '"'
        + (optState[o.key] === 1 ? ' checked' : '') + (dimmed && o.key !== 'direct_source' ? ' disabled' : (!applyOptions ? ' disabled' : ''))
        + '><span class="mv-track"></span></span></label>';
    }).join('') || '<p class="sub">Este XUI não expõe essas opções.</p>';
    const warn = $('#mv-ssh-warn');
    if (warn) warn.innerHTML = (applyOptions && optState.restart_on_edit === 1
      && optState.on_demand !== 1 && !directOn && data && !data.ssh_configured)
      ? '<div class="msg show warn">Restart on Edit precisa da chave do painel (comando de conexão automática na tela Conexão). Sem ela, os canais são movidos mas não restartados.</div>' : '';
    document.querySelectorAll('[data-mv-option]').forEach(el => el.addEventListener('change', () => {
      optState[el.dataset.mvOption] = el.checked ? 1 : 0;
      invalidate(); renderOptions();
    }));
  }

  async function loadOverview(resetSelection = true) {
    try {
      data = await api('/api/tools/move-channels/overview');
      if (resetSelection) {
        sel.all = false; sel.cats.clear(); sel.channels.clear(); sel.excluded.clear(); dest.clear();
      }
      $('#mv-servers').innerHTML = data.servers.map(s =>
        '<label class="check-item"><input type="checkbox" data-mv-server="' + s.id + '"' + (dest.has(s.id) ? ' checked' : '') + '> ' + esc(s.name) + (s.is_main ? ' (principal)' : '') + (s.enabled ? '' : ' (desativado)') + '</label>').join('')
        || '<p class="sub">Nenhum servidor registrado no XUI conectado.</p>';
      document.querySelectorAll('[data-mv-server]').forEach(el => el.addEventListener('change', () => {
        const id = Number(el.dataset.mvServer);
        if (el.checked) dest.add(id); else dest.delete(id);
        invalidate();
      }));
      renderOptions();
      invalidate(); renderCats();
    } catch (e) {
      $('#mv-cats').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>';
      $('#mv-servers').innerHTML = '';
    }
  }

  $('#mv-apply-options').addEventListener('change', e => {
    applyOptions = e.target.checked;
    invalidate(); if (data) renderOptions();
  });
  $('#mv-search').addEventListener('input', () => { if (data) renderCats(); });
  $('#mv-all').addEventListener('change', e => {
    sel.all = e.target.checked;
    if (sel.all) { sel.cats.clear(); sel.channels.clear(); sel.excluded.clear(); }
    invalidate(); renderCats();
  });
  $('#mv-clear').onclick = () => {
    sel.all = false; sel.cats.clear(); sel.channels.clear(); sel.excluded.clear();
    invalidate(); renderCats();
  };

  $('#mv-preview').onclick = async () => {
    preview = null;
    $('#mv-apply').classList.add('hidden');
    if (!dest.size) { $('#mv-out').innerHTML = '<div class="msg show warn">Escolha pelo menos um servidor de destino.</div>'; return; }
    if (!selectedCount()) { $('#mv-out').innerHTML = '<div class="msg show warn">Selecione pelo menos um canal, uma categoria ou tudo.</div>'; return; }
    $('#mv-out').innerHTML = '<p class="sub">Verificando…</p>';
    try {
      const r = await api('/api/tools/move-channels/preview', { method: 'POST', body: JSON.stringify({ selection: selectionPayload(), destination_ids: [...dest], options: optionsPayload() }) });
      preview = r;
      const destNames = r.destination.map(d => d.name).join(', ');
      $('#mv-out').innerHTML = '<div class="msg show warn"><b>' + r.total_selected + '</b> canais selecionados para mover para <b>' + esc(destNames) + '</b>: <b>' + r.to_move + '</b> vão mudar de servidor, <b>' + r.already_there + '</b> já estão no destino e serão pulados'
        + (r.without_link ? ', <b>' + r.without_link + '</b> estão sem servidor e ganham vínculo no destino' : '') + '.<br>'
        + 'Categorias: ' + r.categories.map(c => esc(c.name) + ' (' + c.count + '),').join(' ').replace(/,$/, '') + '.<br>'
        + 'Hoje eles rodam em: ' + (r.current_servers.map(s => esc(s.name) + ': ' + s.count).join(' · ') || 'nenhum servidor') + '.'
        + ((r.options || []).length ? '<br>Opções: ' + r.options.map(o => esc(o.label) + ' = ' + (o.value ? 'ligado' : 'desligado')).join(', ') + '.' : '')
        + ((r.options_unavailable || []).length ? '<br>Não aplica neste XUI: ' + r.options_unavailable.map(o => esc(o.label)).join(', ') + '.' : '')
        + (r.restart && r.restart.requested ? '<br><b>Restart on Edit:</b> ' + r.restart.channels + ' canais serão restartados ao final em ' + esc(r.restart.destination.join(', ')) + (r.restart.warning ? '. <b>' + esc(r.restart.warning) + '</b>' : '.') : '')
        + '</div>'
        + (r.examples.length ? '<p class="sub">Exemplos: ' + r.examples.map(esc).join(', ') + (r.total_selected > r.examples.length ? '…' : '') + '</p>' : '');
      if (r.to_move > 0 || (r.options || []).length) $('#mv-apply').classList.remove('hidden');
    } catch (e) { $('#mv-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
  };

  $('#mv-apply').onclick = async () => {
    if (!preview || (!preview.to_move && !(preview.options || []).length)) return;
    const destNames = preview.destination.map(d => d.name).join(', ');
    const optText = (preview.options || []).length ? ' Opções: ' + preview.options.map(o => o.label + ' = ' + (o.value ? 'ligado' : 'desligado')).join(', ') + '.' : '';
    if (!confirm('Mover ' + preview.to_move + ' canais para ' + destNames + '? Eles passam a rodar só nesse(s) servidor(es). ' + preview.already_there + ' já estão lá e serão pulados no mover.' + optText)) return;
    $('#mv-apply').disabled = true;
    $('#mv-out').innerHTML = '<p class="sub">Movendo em lotes…</p>';
    try {
      const r = await api('/api/tools/move-channels/start', { method: 'POST', body: JSON.stringify({ selection: selectionPayload(), destination_ids: [...dest], options: optionsPayload() }) });
      preview = null;
      $('#mv-apply').classList.add('hidden');
      pollJob(r.job_id);
    } catch (e) {
      $('#mv-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>';
      $('#mv-apply').disabled = false;
    }
  };

  await loadOverview();
  // Retoma mover canais em andamento ao abrir a tela.
  try {
    const r = await api('/api/jobs');
    const job = (r.jobs || []).find(j => j.kind === 'move-channels');
    if (job && job.status === 'running') {
      renderJob(job);
      $('#mv-out').innerHTML = '<p class="sub">Mover canais em andamento — retomando o progresso…</p>';
      pollJob(job.id);
    }
  } catch (e) { /* sem job anterior */ }
}

/* ---------------- Organizar buquês ---------------- */
async function vOrganizarBuques() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Organizar buquês</h1>
    <p>Move canais de um buquê para outro em massa, do mesmo jeito do Mover canais. Escolha o buquê de origem, marque canais escolhidos, a categoria inteira ou tudo, escolha o buquê de destino e confira a prévia antes de aplicar. Link, nome e categoria do canal não mudam.</p></div>
  <div class="tool-box"><h3>Origem, destino e modo</h3>
    <p class="sub"><strong>Mover</strong> tira o canal do buquê de origem e coloca no destino — ideal para canal adulto que subiu no meio dos normais. <strong>Só adicionar</strong> coloca no destino e mantém onde ele já está. Quem já está no destino não duplica.</p>
    <div class="cover-toolbar">
      <label>Buquê de origem <select id="bq-source"><option value="0">Todos os canais</option></select></label>
      <label>Buquê de destino <select id="bq-dest"><option value="">Escolha o destino…</option></select></label>
      <label class="select-all"><input type="radio" name="bq-mode" value="move" checked> Mover</label>
      <label class="select-all"><input type="radio" name="bq-mode" value="add"> Só adicionar</label>
    </div>
    <div id="bq-warn"></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Canais por categoria</h3>
    <div class="cover-toolbar">
      <input class="search" id="bq-search" type="search" placeholder="Buscar categoria ou canal…">
      <label class="select-all"><input type="checkbox" id="bq-all"> Selecionar tudo</label>
      <button class="btn secondary" id="bq-clear">Limpar seleção</button>
      <span class="cover-count" id="bq-count"></span>
    </div>
    <div id="bq-cats"><p class="sub">Lendo os buquês do XUI…</p></div>
    <div class="actions">
      <button class="btn secondary" id="bq-preview">Verificar prévia</button>
      <button class="btn hidden" id="bq-apply">Aplicar</button>
      <button class="btn secondary hidden" id="bq-abort">Abortar</button>
    </div>
    <div id="bq-out" style="margin-top:10px"></div>
    <div class="progress-wrap" id="bq-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="bq-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="bq-meta"></div></div>
    <div id="bq-report" style="margin-top:12px"></div>
  </div>`;

  let data = null;
  let preview = null;
  const sel = { all: false, cats: new Set(), channels: new Set(), excluded: new Set() };
  const openCats = new Set();
  const sourceId = () => Number($('#bq-source').value || 0);
  const destId = () => Number($('#bq-dest').value || 0);
  const mode = () => (document.querySelector('input[name="bq-mode"]:checked') || {}).value || 'move';
  const bouquetName = id => (data.bouquets.find(b => b.id === id) || {}).name || ('Buquê ' + id);
  const scoped = () => data.channels.filter(ch => !sourceId() || ch.bouquet_ids.includes(sourceId()));
  const covered = ch => sel.all || sel.channels.has(ch.id) || ch.category_ids.some(c => sel.cats.has(c));
  const isSelected = ch => covered(ch) && !sel.excluded.has(ch.id);
  const selectedCount = () => scoped().filter(isSelected).length;

  function warn() {
    const el = $('#bq-warn');
    if (mode() === 'move' && !sourceId()) {
      el.innerHTML = '<div class="msg show warn">Origem <strong>Todos os canais</strong> no modo <strong>Mover</strong>: os canais selecionados saem de <strong>todos os outros buquês</strong> e ficam só no buquê de destino.</div>';
    } else if (sourceId() && sourceId() === destId()) {
      el.innerHTML = '<div class="msg show warn">O buquê de destino precisa ser diferente do buquê de origem.</div>';
    } else el.innerHTML = '';
  }

  function invalidate() {
    preview = null;
    $('#bq-apply').classList.add('hidden');
    $('#bq-out').innerHTML = '';
    if (data) $('#bq-count').innerHTML = '<b>' + selectedCount() + '</b> de ' + scoped().length + ' canais selecionados';
    $('#bq-all').checked = sel.all;
    warn();
  }

  function channelRow(ch) {
    const bqs = ch.bouquet_ids.length ? ch.bouquet_ids.map(bouquetName).join(', ') : 'sem buquê';
    return '<label class="mv-channel"><input type="checkbox" data-bq-channel="' + ch.id + '"' + (isSelected(ch) ? ' checked' : '') + '><span class="nm">' + esc(ch.name) + '</span><span class="sv">' + esc(bqs) + '</span></label>';
  }

  function renderCats() {
    const q = ($('#bq-search').value || '').trim().toLowerCase();
    const scope = scoped();
    const cats = data.categories
      .map(c => ({ ...c, members: scope.filter(ch => ch.category_ids.includes(c.id)) }))
      .filter(c => c.members.length)
      .filter(c => !q || c.name.toLowerCase().includes(q)
        || c.members.some(ch => ch.name.toLowerCase().includes(q)));
    if (!cats.length) { $('#bq-cats').innerHTML = '<p class="sub">Nenhuma categoria ou canal encontrado nessa origem/busca.</p>'; return; }
    $('#bq-cats').innerHTML = cats.map(c => {
      const selectedInCat = c.members.filter(isSelected).length;
      const allInCat = c.members.length > 0 && selectedInCat === c.members.length;
      let channelsHtml = '';
      if (openCats.has(c.id)) {
        const visible = q && !c.name.toLowerCase().includes(q)
          ? c.members.filter(ch => ch.name.toLowerCase().includes(q)) : c.members;
        channelsHtml = '<div class="mv-channels">' + visible.slice(0, 500).map(channelRow).join('')
          + (visible.length > 500 ? '<p class="sub">Mostrando 500 de ' + visible.length + ' canais — use a busca ou marque a categoria inteira.</p>' : '')
          + '</div>';
      }
      return '<div class="mv-cat"><div class="mv-cat-head">'
        + '<input type="checkbox" data-bq-cat="' + c.id + '"' + (allInCat ? ' checked' : '') + (selectedInCat > 0 && !allInCat ? ' data-indeterminate="1"' : '') + '>'
        + '<div><div class="mv-cat-name">' + esc(c.name) + ' <span class="mv-cat-meta">(' + c.members.length + ' canais' + (selectedInCat ? ', ' + selectedInCat + ' selecionados' : '') + ')</span></div></div>'
        + '<button class="btn secondary" data-bq-open="' + c.id + '">' + (openCats.has(c.id) ? 'Fechar' : 'Abrir canais') + '</button>'
        + '</div>' + channelsHtml + '</div>';
    }).join('');
    document.querySelectorAll('[data-indeterminate]').forEach(el => { el.indeterminate = true; });
    document.querySelectorAll('[data-bq-cat]').forEach(el => el.addEventListener('change', () => toggleCat(Number(el.dataset.bqCat), el.checked)));
    document.querySelectorAll('[data-bq-open]').forEach(el => el.addEventListener('click', () => {
      const id = Number(el.dataset.bqOpen);
      if (openCats.has(id)) openCats.delete(id); else openCats.add(id);
      renderCats();
    }));
    document.querySelectorAll('[data-bq-channel]').forEach(el => el.addEventListener('change', () => toggleChannel(Number(el.dataset.bqChannel), el.checked)));
  }

  function toggleCat(catId, checked) {
    if (checked) {
      sel.cats.add(catId);
      scoped().filter(ch => ch.category_ids.includes(catId)).forEach(ch => sel.excluded.delete(ch.id));
    } else {
      if (sel.all) {
        sel.all = false;
        data.categories.forEach(c => { if (c.id !== catId) sel.cats.add(c.id); });
      }
      sel.cats.delete(catId);
      scoped().filter(ch => ch.category_ids.includes(catId)).forEach(ch => sel.channels.delete(ch.id));
    }
    invalidate(); renderCats();
  }

  function toggleChannel(channelId, checked) {
    const ch = data.channels.find(c => c.id === channelId);
    if (checked) {
      sel.excluded.delete(channelId);
      if (!covered(ch)) sel.channels.add(channelId);
    } else {
      sel.channels.delete(channelId);
      if (covered(ch)) sel.excluded.add(channelId);
    }
    invalidate(); renderCats();
  }

  function selectionPayload() {
    return { all: sel.all, category_ids: [...sel.cats], channel_ids: [...sel.channels], excluded_channel_ids: [...sel.excluded] };
  }
  function payload() {
    return { selection: selectionPayload(), source_id: sourceId(), destination_id: destId(), mode: mode() };
  }

  function renderJob(job) {
    const s = JSON.parse(job.summary || '{}');
    const tot = s.total || 0, done = s.processed || 0;
    const pct = tot ? Math.round(done / tot * 100) : (job.status === 'running' ? 0 : 100);
    $('#bq-progress').classList.add('show');
    $('#bq-fill').style.width = pct + '%';
    $('#bq-meta').innerHTML = '<span><b>' + done + '</b> / ' + tot + ' canais (' + pct + '%)</span><span><b>' + (s.changed || 0) + '</b> alterados</span><span><b>' + (s.skipped || 0) + '</b> já estavam como ficariam</span>';
    if (job.status !== 'running') {
      $('#bq-abort').classList.add('hidden');
      $('#bq-apply').disabled = false;
      const destName = (s.destination || {}).name || '';
      $('#bq-report').innerHTML = (job.status === 'aborted' ? '<div class="msg show warn">Organizar buquês abortado — o que já foi alterado fica como está.</div>' : '')
        + '<div class="msg show ' + (job.status === 'error' ? 'err' : 'ok') + '">Pronto: <b>' + (s.changed || 0) + '</b> canais alterados para o buquê <b>' + esc(destName) + '</b> (' + (s.added || 0) + ' entraram no destino, ' + (s.removed || 0) + ' saíram de outro buquê), <b>' + (s.skipped || 0) + '</b> já estavam como ficariam.</div>'
        + '<div class="actions" style="margin-top:10px"><button class="btn secondary" id="bq-copy-report">Copiar relatório</button><span class="sub" id="bq-copy-out"></span></div>';
      const cp = $('#bq-copy-report');
      if (cp) cp.onclick = async () => {
        try { await navigator.clipboard.writeText(s.report_text || ''); $('#bq-copy-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#bq-copy-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
      loadOverview(false);
    }
  }

  function pollJob(jobId) {
    if (window._bqTimer) { clearInterval(window._bqTimer); window._bqTimer = null; }
    $('#bq-abort').classList.remove('hidden');
    $('#bq-abort').onclick = async () => {
      if (!confirm('Abortar o organizar buquês? Os canais já alterados ficam como estão.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#bq-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#bq-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderJob(job);
        if (job.status !== 'running') { clearInterval(timer); window._bqTimer = null; }
      } catch (e) {
        if (++fails >= 5) { clearInterval(timer); window._bqTimer = null; $('#bq-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
      }
    }, 2000);
    window._bqTimer = timer;
  }

  async function loadOverview(resetSelection = true) {
    try {
      const keepSource = sourceId(), keepDest = destId();
      data = await api('/api/tools/bouquet-organize/overview');
      if (resetSelection) {
        sel.all = false; sel.cats.clear(); sel.channels.clear(); sel.excluded.clear();
      }
      $('#bq-source').innerHTML = '<option value="0">Todos os canais (' + data.total_channels + ')</option>'
        + data.bouquets.map(b => '<option value="' + b.id + '">' + esc(b.name) + ' (' + b.count + ' canais)</option>').join('');
      $('#bq-dest').innerHTML = '<option value="">Escolha o destino…</option>'
        + data.bouquets.map(b => '<option value="' + b.id + '">' + esc(b.name) + ' (' + b.count + ' canais)</option>').join('');
      if (keepSource) $('#bq-source').value = String(keepSource);
      if (keepDest) $('#bq-dest').value = String(keepDest);
      invalidate(); renderCats();
    } catch (e) {
      $('#bq-cats').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>';
    }
  }

  $('#bq-source').addEventListener('change', () => {
    sel.all = false; sel.cats.clear(); sel.channels.clear(); sel.excluded.clear();
    if (data) { invalidate(); renderCats(); }
  });
  $('#bq-dest').addEventListener('change', () => { if (data) invalidate(); });
  document.querySelectorAll('input[name="bq-mode"]').forEach(el => el.addEventListener('change', () => { if (data) invalidate(); }));
  $('#bq-search').addEventListener('input', () => { if (data) renderCats(); });
  $('#bq-all').addEventListener('change', e => {
    sel.all = e.target.checked;
    if (sel.all) { sel.cats.clear(); sel.channels.clear(); sel.excluded.clear(); }
    invalidate(); renderCats();
  });
  $('#bq-clear').onclick = () => {
    sel.all = false; sel.cats.clear(); sel.channels.clear(); sel.excluded.clear();
    invalidate(); renderCats();
  };

  $('#bq-preview').onclick = async () => {
    preview = null;
    $('#bq-apply').classList.add('hidden');
    if (!destId()) { $('#bq-out').innerHTML = '<div class="msg show warn">Escolha o buquê de destino.</div>'; return; }
    if (sourceId() && sourceId() === destId()) { $('#bq-out').innerHTML = '<div class="msg show warn">O buquê de destino precisa ser diferente do buquê de origem.</div>'; return; }
    if (!selectedCount()) { $('#bq-out').innerHTML = '<div class="msg show warn">Selecione pelo menos um canal, uma categoria ou tudo.</div>'; return; }
    $('#bq-out').innerHTML = '<p class="sub">Verificando…</p>';
    try {
      const r = await api('/api/tools/bouquet-organize/preview', { method: 'POST', body: JSON.stringify(payload()) });
      preview = r;
      $('#bq-out').innerHTML = '<div class="msg show warn"><b>' + r.total_selected + '</b> canais selecionados de <b>' + esc(r.source.name) + '</b> para <b>' + esc(r.destination.name) + '</b> (' + (r.mode === 'move' ? 'mover' : 'só adicionar') + '): <b>' + r.to_change + '</b> vão mudar, <b>' + r.already_in_destination + '</b> já estão no destino (não duplicam), <b>' + r.unchanged + '</b> já estão como ficariam e serão pulados.<br>'
        + (r.removed_from.length ? 'Saem de: ' + r.removed_from.map(x => esc(x.name) + ': ' + x.count).join(' · ') + '.<br>' : '')
        + 'Categorias: ' + r.categories.map(c => esc(c.name) + ' (' + c.count + ')').join(', ') + '.'
        + (r.warning ? '<br><strong>' + esc(r.warning) + '</strong>' : '')
        + '</div>'
        + (r.examples.length ? '<p class="sub">Exemplos: ' + r.examples.map(esc).join(', ') + (r.total_selected > r.examples.length ? '…' : '') + '</p>' : '');
      if (r.to_change > 0) $('#bq-apply').classList.remove('hidden');
    } catch (e) { $('#bq-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>'; }
  };

  $('#bq-apply').onclick = async () => {
    if (!preview || !preview.to_change) return;
    const verb = preview.mode === 'move' ? 'Mover' : 'Adicionar';
    if (!confirm(verb + ' ' + preview.to_change + ' canais de ' + preview.source.name + ' para ' + preview.destination.name + '? '
      + preview.already_in_destination + ' já estão no destino e não duplicam. Link, nome e categoria não mudam.')) return;
    $('#bq-apply').disabled = true;
    $('#bq-out').innerHTML = '<p class="sub">Aplicando em lotes…</p>';
    try {
      const r = await api('/api/tools/bouquet-organize/start', { method: 'POST', body: JSON.stringify(payload()) });
      preview = null;
      $('#bq-apply').classList.add('hidden');
      pollJob(r.job_id);
    } catch (e) {
      $('#bq-out').innerHTML = '<div class="msg show err">' + esc(e.message) + '</div>';
      $('#bq-apply').disabled = false;
    }
  };

  await loadOverview();
  // Retoma organizar buquês em andamento ao abrir a tela.
  try {
    const r = await api('/api/jobs');
    const job = (r.jobs || []).find(j => j.kind === 'bouquet-organize');
    if (job && job.status === 'running') {
      renderJob(job);
      $('#bq-out').innerHTML = '<p class="sub">Organizar buquês em andamento — retomando o progresso…</p>';
      pollJob(job.id);
    }
  } catch (e) { /* sem job anterior */ }
}

/* ---------------- Faxina do catálogo ---------------- */
/* Varredura somente leitura que aponta duplicados prováveis, sem
   capa/capa quebrada, sem sinopse/nota/ano. Nada apaga sozinho:
   o cliente seleciona, confirma, ou marca manter/ignorar.
   Full HD x 4K x cinema não é duplicidade: versões do mesmo
   título são só informativas. */
async function vFaxina() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Faxina do catálogo</h1>
    <p>A faxina <strong>varre filmes e séries</strong> e aponta o que pode estar sujando o catálogo: <strong>duplicados prováveis, sem capa ou capa quebrada, sem sinopse, sem nota e sem ano</strong>. <strong>Nada é apagado sozinho</strong>: você seleciona os itens, confere e confirma — ou marca <strong>manter/ignorar</strong> para o item não ser apontado de novo. Mesmo filme em <strong>Full HD, 4K e cinema não é duplicidade</strong>: versões do mesmo título aparecem só como informação, nunca como sugestão de apagar.</p></div>
  <div class="tool-box"><h3>Varredura</h3>
    <div class="actions">
      <button class="btn primary" id="fx-scan">Varrer o catálogo</button>
      <button class="btn secondary" id="fx-tmdb">Abrir Correção TMDB</button>
      <button class="btn secondary" id="fx-restore" style="display:none">Restaurar ignorados</button>
    </div>
    <p class="sub">A varredura roda em segundo plano e só lê o XUI (inclusive testando se as capas respondem). Pode sair da tela e voltar. Para itens sem sinopse, capa, nota ou ano, a <strong>Correção TMDB</strong> costuma resolver sem apagar nada.</p>
    <div id="fx-out" style="margin-top:10px"></div>
    <div id="fx-summary" style="margin-top:12px"></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Achados para você decidir</h3>
    <div class="actions" id="fx-actions" style="display:none">
      <button class="btn" id="fx-delete">Apagar selecionados</button>
      <button class="btn secondary" id="fx-ignore">Manter/ignorar selecionados</button>
      <span class="sub" id="fx-selected-count"></span>
    </div>
    <div id="fx-findings" style="margin-top:12px"><p class="sub">Carregando…</p></div>
  </div>
  <div class="tool-box" style="margin-top:14px"><h3>Versões do mesmo título (só informação)</h3>
    <div id="fx-versions"><p class="sub">Carregando…</p></div>
  </div>`;
  const fmtWhen = iso => iso ? new Date(iso).toLocaleString('pt-BR', { day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit' }) : '—';
  const reasonOrder = ['duplicado', 'sem_capa', 'capa_quebrada', 'sem_sinopse', 'sem_nota', 'sem_ano'];
  let timer = null;
  let lastScan = null;
  function selectedKeys() {
    return [...new Set([...document.querySelectorAll('.fx-check:checked')].map(c => c.dataset.key))];
  }
  function updateSelected() {
    const n = selectedKeys().length;
    $('#fx-selected-count').textContent = n ? `${n} item(ns) selecionado(s)` : 'Nenhum item selecionado';
    $('#fx-delete').disabled = !n;
    $('#fx-ignore').disabled = !n;
  }
  function render(r) {
    lastScan = r.last_scan;
    $('#fx-scan').disabled = !!r.running;
    $('#fx-restore').style.display = r.ignored_total ? '' : 'none';
    $('#fx-restore').textContent = `Restaurar ignorados (${r.ignored_total})`;
    const job = r.job || {};
    const phaseLabel = { lendo: 'Lendo filmes e séries do XUI', capas: 'Testando as capas', analisando: 'Analisando duplicados e metadados', concluido: 'Concluído' };
    if (r.running) {
      $('#fx-summary').innerHTML = `<p class="sub"><strong>${phaseLabel[job.phase] || 'Varrendo o catálogo'}${job.total ? `: ${job.done} de ${job.total} capas (${job.percent}%)` : '…'}</strong></p>
        <div class="progress-track"><div class="progress-fill" style="width:${job.percent || 5}%"></div></div>`;
    } else if (!lastScan) {
      $('#fx-summary').innerHTML = '<p class="sub">Nenhuma varredura ainda. Clique em <strong>Varrer o catálogo</strong> para ver os achados.</p>';
      $('#fx-findings').innerHTML = '<p class="sub">Os achados aparecem aqui depois da varredura.</p>';
      $('#fx-versions').innerHTML = '<p class="sub">As versões do mesmo título aparecem aqui depois da varredura.</p>';
      $('#fx-actions').style.display = 'none';
      return;
    } else {
      const s = lastScan;
      $('#fx-summary').innerHTML = `
        <div class="totals" style="grid-template-columns:repeat(auto-fit,minmax(150px,1fr))">
          <div class="total"><div class="num">${s.total_items}</div><div class="lbl">itens varridos (${s.movies} filmes, ${s.series} séries)</div></div>
          <div class="total"><div class="num ${s.findings_total ? 'amber' : 'green'}">${s.findings_total}</div><div class="lbl">achados para decidir</div></div>
          <div class="total"><div class="num">${s.counts.duplicado || 0}</div><div class="lbl">duplicados prováveis</div></div>
          <div class="total"><div class="num">${(s.counts.sem_capa || 0) + (s.counts.capa_quebrada || 0)}</div><div class="lbl">problemas de capa</div></div>
        </div>
        <p class="sub">Última varredura: ${fmtWhen(s.at)}${s.ignored_total ? ` · ${s.ignored_total} item(ns) ignorados por você (não são apontados)` : ''}${s.findings_truncated ? ' · mostrando os primeiros achados da lista; resolva e varra de novo para ver o restante' : ''}</p>`;
    }
    if (!lastScan) return;
    const s = lastScan;
    if (s.clean || !s.findings.length) {
      $('#fx-findings').innerHTML = '<div class="msg show ok">🎉 Catálogo limpo: nenhum achado na última varredura.</div>';
      $('#fx-actions').style.display = 'none';
    } else {
      $('#fx-actions').style.display = '';
      const byKey = {};
      s.findings.forEach(f => { byKey[f.key] = f; });
      $('#fx-findings').innerHTML = reasonOrder.map(reason => {
        const items = s.findings.filter(f => f.reasons.includes(reason));
        if (!items.length) return '';
        return `<h4 style="margin:16px 0 6px">${esc(s.reason_labels[reason] || reason)} (${items.length})</h4>` +
          items.map(f => `<div class="epg-row"><label style="display:flex;gap:10px;align-items:flex-start;cursor:pointer">
            <input type="checkbox" class="fx-check" data-key="${esc(f.key)}" style="margin-top:4px">
            <span><span class="title">${esc(f.name)} <span class="tag ${f.kind === 'movie' ? 'info' : 'same'}">${f.kind === 'movie' ? 'filme' : 'série' + (f.episodes ? ' · ' + f.episodes + ' episódio(s)' : '')}</span></span>
            <span class="meta" style="display:block">${esc(f.category)} · qualidade: ${esc(f.quality)}${f.year ? ' · ' + f.year : ''}${f.rating ? ' · nota ' + String(f.rating).replace('.', ',') : ''} · motivos: ${f.reasons.map(x => esc(s.reason_labels[x] || x)).join(', ')}${f.duplicate_group ? `<br>Grupo com ${f.duplicate_group.count} itens equivalentes${f.duplicate_group.others.length ? ': ' + f.duplicate_group.others.map(esc).join(' · ') : ''}` : ''}</span></span>
          </label></div>`).join('');
      }).join('');
      document.querySelectorAll('.fx-check').forEach(c => {
        c.onchange = () => {
          document.querySelectorAll(`.fx-check[data-key="${CSS.escape(c.dataset.key)}"]`)
            .forEach(other => { other.checked = c.checked; });
          updateSelected();
        };
      });
      updateSelected();
    }
    $('#fx-versions').innerHTML = s.versions && s.versions.length
      ? '<p class="sub">Estes títulos existem em mais de uma qualidade. Isso é normal e <strong>não é duplicidade</strong> — ficam aqui só para você saber.</p>' +
        s.versions.map(v => `<div class="epg-row"><div>
          <div class="title">${esc(v.name)}</div>
          <div class="meta">Versões: ${v.items.map(i => `${esc(i.quality)} (${esc(i.category)})`).join(' · ')}</div>
        </div></div>`).join('')
      : '<p class="sub">Nenhum título em versões de qualidade diferentes na última varredura.</p>';
  }
  async function load() {
    try {
      const r = await api('/api/tools/catalog-cleanup');
      render(r);
      if (r.running && !timer) timer = setInterval(load, 3000);
      else if (!r.running && timer) { clearInterval(timer); timer = null; }
    } catch (e) { $('#fx-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#fx-scan').onclick = async () => {
    $('#fx-scan').disabled = true;
    try {
      await api('/api/tools/catalog-cleanup/scan', { method: 'POST', body: '{}' });
      $('#fx-out').innerHTML = '<p class="sub">Varrendo o catálogo em segundo plano — pode sair da tela e voltar. Nada será apagado.</p>';
      load();
    } catch (e) { $('#fx-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#fx-scan').disabled = false; }
  };
  $('#fx-tmdb').onclick = () => show('tmdb');
  $('#fx-restore').onclick = async () => {
    if (!confirm('Restaurar os itens ignorados? Eles voltam a poder ser apontados na próxima varredura. Nada é apagado.')) return;
    try {
      await api('/api/tools/catalog-cleanup/restore-ignored', { method: 'POST', body: '{}' });
      $('#fx-out').innerHTML = '<div class="msg show ok">Ignorados restaurados. Varra o catálogo de novo para vê-los.</div>';
      load();
    } catch (e) { $('#fx-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#fx-ignore').onclick = async () => {
    const keys = selectedKeys();
    if (!keys.length) return;
    const byKey = {};
    (lastScan.findings || []).forEach(f => { byKey[f.key] = f; });
    try {
      const r = await api('/api/tools/catalog-cleanup/ignore', { method: 'POST', body: JSON.stringify({ items: keys.map(k => ({ key: k, name: byKey[k] ? byKey[k].name : '' })) }) });
      $('#fx-out').innerHTML = `<div class="msg show ok">${r.added} item(ns) marcados como manter/ignorar. Varra de novo para atualizar a lista.</div>`;
      load();
    } catch (e) { $('#fx-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#fx-delete').onclick = async () => {
    const keys = selectedKeys();
    if (!keys.length) return;
    const byKey = {};
    (lastScan.findings || []).forEach(f => { byKey[f.key] = f; });
    const names = keys.map(k => byKey[k] ? `${byKey[k].name} (${byKey[k].kind === 'movie' ? 'filme' : 'série'})` : k);
    const preview = names.slice(0, 10).join('\n• ') + (names.length > 10 ? `\n…e mais ${names.length - 10}` : '');
    if (!confirm(`Apagar ${keys.length} item(ns) selecionado(s) do XUI?\n\n• ${preview}\n\nSérie apaga junto os episódios dela. Os itens saem dos buquês e não têm volta pelo painel.`)) return;
    $('#fx-delete').disabled = true;
    try {
      const r = await api('/api/tools/catalog-cleanup/delete', { method: 'POST', body: JSON.stringify({ keys, confirm: true }) });
      $('#fx-out').innerHTML = `<div class="msg show ok">${r.deleted} item(ns) apagados, só os que você selecionou e confirmou.${r.missing ? ` ${r.missing} já não existiam e foram pulados.` : ''}</div>`;
      load();
    } catch (e) { $('#fx-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; updateSelected(); }
  };
  load();
}

/* ---------------- Limpeza de linhas ---------------- */
async function vLinhas() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Limpeza</h1>
    <p>Linha e revenda antigas acumuladas pesam o banco e o backup. Aqui você vê quantas linhas estão <strong>ativas, desativadas, vencidas e em teste</strong> e quantas revendas estão <strong>ativas, desativadas e bloqueadas</strong>, escolhe o critério, confere a prévia e só então apaga. <strong>Linha ativa e válida, revenda ativa e administrador nunca são apagados</strong> por esta ferramenta.</p></div>
  <div class="tool-grid">
  <div class="tool-box"><h3>Como estão as linhas</h3>
    <p class="sub">Leitura das linhas cadastradas no XUI conectado. Nada é alterado nesta etapa.</p>
    <div class="actions"><button class="btn secondary" id="ln-stats">Atualizar números</button></div>
    <div id="ln-stats-out" style="margin-top:10px"><p class="sub">Lendo as linhas…</p></div>
  </div>
  <div class="tool-box"><h3>Limpar linhas antigas</h3>
    <p class="sub">Escolha o critério e verifique a prévia — nada é apagado nela. Apagar é definitivo, sem volta.</p>
    <div class="field"><label>Critério</label>
      <label class="select-all"><input type="radio" name="ln-criterion" value="expired_days" checked> Vencidas há mais de <input id="ln-days" type="number" onfocus="this.select()" min="0" max="36500" value="365" style="width:80px"> dias</label>
      <label class="select-all"><input type="radio" name="ln-criterion" value="trials_dead"> Testes vencidos/desativados</label>
      <label class="select-all"><input type="radio" name="ln-criterion" value="disabled"> Desativadas</label></div>
    <div class="actions"><button class="btn secondary" id="ln-preview">Verificar prévia</button>
    <button class="btn secondary hidden" id="ln-copy">Copiar lista</button>
    <button class="btn danger hidden" id="ln-delete">Apagar linhas</button>
    <button class="btn secondary hidden" id="ln-abort">Abortar</button></div>
    <div id="ln-out" style="margin-top:10px"></div>
    <div class="progress-wrap" id="ln-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="ln-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="ln-meta"></div></div>
    <div id="ln-report" style="margin-top:12px"></div>
  </div>
  <div class="tool-box"><h3>Como estão as revendas</h3>
    <p class="sub">Leitura das revendas cadastradas no XUI conectado. Nada é alterado nesta etapa.</p>
    <div class="actions"><button class="btn secondary" id="rs-stats">Atualizar números</button></div>
    <div id="rs-stats-out" style="margin-top:10px"><p class="sub">Lendo as revendas…</p></div>
  </div>
  <div class="tool-box"><h3>Limpar revendas paradas</h3>
    <p class="sub">Escolha o critério e verifique a prévia — nada é apagado nela. Apagar é definitivo, sem volta. As linhas de cliente da revenda são <strong>desvinculadas e mantidas</strong> funcionando, e as sub-revendas também ficam.</p>
    <div class="field"><label>Critério</label>
      <label class="select-all"><input type="radio" name="rs-criterion" value="inactive_all" checked> Desativadas e bloqueadas (tudo que não está ativo)</label>
      <label class="select-all"><input type="radio" name="rs-criterion" value="disabled"> Só desativadas</label>
      <label class="select-all"><input type="radio" name="rs-criterion" value="blocked"> Só bloqueadas</label></div>
    <div class="actions"><button class="btn secondary" id="rs-preview">Verificar prévia</button>
    <button class="btn secondary hidden" id="rs-copy">Copiar lista</button>
    <button class="btn danger hidden" id="rs-delete">Apagar revendas</button>
    <button class="btn secondary hidden" id="rs-abort">Abortar</button></div>
    <div id="rs-out" style="margin-top:10px"></div>
    <div class="progress-wrap" id="rs-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="rs-fill" style="width:0%"></div></div>
    <div class="progress-meta" id="rs-meta"></div></div>
    <div id="rs-report" style="margin-top:12px"></div>
  </div>
  </div>`;
  const CRIT_LABEL = { expired_days: 'vencidas', trials_dead: 'testes vencidos/desativados', disabled: 'desativadas' };
  const criterion = () => document.querySelector('input[name="ln-criterion"]:checked').value;
  const days = () => { const v = parseInt($('#ln-days').value, 10); return Number.isNaN(v) ? 365 : Math.min(36500, Math.max(0, v)); };
  let preview = null;

  async function loadStats() {
    $('#ln-stats-out').innerHTML = '<p class="sub">Lendo as linhas…</p>';
    try {
      const r = await api('/api/tools/lines/stats', { method: 'POST', body: '{}' });
      const c = r.counts || {};
      $('#ln-stats-out').innerHTML = `<div class="totals">
        <div class="total"><div class="num">${r.total}</div><div class="lbl">total de linhas</div></div>
        <div class="total"><div class="num green">${c.ativas || 0}</div><div class="lbl">ativas</div></div>
        <div class="total"><div class="num">${c.desativadas || 0}</div><div class="lbl">desativadas</div></div>
        <div class="total"><div class="num amber">${c.vencidas || 0}</div><div class="lbl">vencidas</div></div>
        <div class="total"><div class="num blue">${c.testes_ativos || 0}</div><div class="lbl">testes ativos</div></div>
        <div class="total"><div class="num">${c.testes_desativados || 0}</div><div class="lbl">testes desativados/vencidos</div></div></div>`;
    } catch (e) { $('#ln-stats-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#ln-stats').onclick = loadStats;
  loadStats();

  document.querySelectorAll('input[name="ln-criterion"]').forEach(r => r.addEventListener('change', () => {
    preview = null;
    $('#ln-delete').classList.add('hidden'); $('#ln-copy').classList.add('hidden');
    $('#ln-out').innerHTML = '';
  }));

  $('#ln-preview').onclick = async () => {
    preview = null;
    $('#ln-delete').classList.add('hidden'); $('#ln-copy').classList.add('hidden');
    $('#ln-out').innerHTML = '<p class="sub">Verificando…</p>';
    try {
      const r = await api('/api/tools/lines/preview', { method: 'POST', body: JSON.stringify({ criterion: criterion(), days: days() }) });
      preview = r;
      if (!r.count) { const t = r.criterion === 'expired_days' ? `vencidas há mais de ${r.days} dias` : CRIT_LABEL[r.criterion]; $('#ln-out').innerHTML = `<div class="msg show">Nenhuma linha entra nesse critério (${esc(t)}). Nada seria apagado.</div>`; return; }
      const critTxt = r.criterion === 'expired_days' ? `vencidas há mais de ${r.days} dias` : CRIT_LABEL[r.criterion];
      $('#ln-out').innerHTML = `<div class="msg show warn"><b>${r.count}</b> linhas ${esc(critTxt)} seriam apagadas, de um total de <b>${r.total}</b>. Linhas ativas/válidas não entram.</div>` +
        r.examples.map(e => `<div class="epg-row"><div><div class="title">${esc(e.username)}</div><div class="meta">${esc(e.category)} · vencimento: ${esc(e.exp_date)}</div></div></div>`).join('') +
        (r.count > r.examples.length ? `<p class="sub">… e mais ${r.count - r.examples.length} linhas (copie a lista para ver todas).</p>` : '');
      $('#ln-delete').classList.remove('hidden'); $('#ln-copy').classList.remove('hidden');
    } catch (e) { $('#ln-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#ln-copy').onclick = async () => {
    if (!preview) return;
    try { await navigator.clipboard.writeText((preview.usernames || []).join('\n')); $('#ln-out').insertAdjacentHTML('beforeend', '<p class="sub">Lista copiada.</p>'); }
    catch (e) { $('#ln-out').insertAdjacentHTML('beforeend', '<p class="sub">Não foi possível copiar automaticamente.</p>'); }
  };

  function renderJob(job) {
    const s = JSON.parse(job.summary || '{}');
    const tot = s.total || 0, done = s.processed || 0;
    const pct = tot ? Math.round(done / tot * 100) : (job.status === 'running' ? 0 : 100);
    $('#ln-progress').classList.add('show');
    $('#ln-fill').style.width = pct + '%';
    $('#ln-meta').innerHTML = `<span><b>${done}</b> / ${tot} linhas (${pct}%)</span><span><b>${s.deleted || 0}</b> apagadas</span>`;
    if (job.status !== 'running') {
      $('#ln-abort').classList.add('hidden');
      $('#ln-delete').disabled = false;
      $('#ln-report').innerHTML = (job.status === 'aborted' ? '<div class="msg show warn">Limpeza abortada — o que já foi apagado não volta.</div>' : '') +
        `<div class="msg show ${job.status === 'error' ? 'err' : 'ok'}">Pronto: <b>${s.deleted || 0}</b> linhas apagadas, <b>${s.links_removed || 0}</b> registros de vínculo limpos.</div>` +
        `<div class="actions" style="margin-top:10px"><button class="btn secondary" id="ln-copy-report">Copiar relatório</button><span class="sub" id="ln-copy-report-out"></span></div>`;
      const cp = $('#ln-copy-report');
      if (cp) cp.onclick = async () => {
        try { await navigator.clipboard.writeText(s.report_text || ''); $('#ln-copy-report-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#ln-copy-report-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
      loadStats();
    }
  }
  function pollJob(jobId) {
    if (window._lnTimer) { clearInterval(window._lnTimer); window._lnTimer = null; }
    $('#ln-abort').classList.remove('hidden');
    $('#ln-abort').onclick = async () => {
      if (!confirm('Abortar a limpeza? As linhas já apagadas não voltam.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#ln-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#ln-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderJob(job);
        if (job.status !== 'running') { clearInterval(timer); window._lnTimer = null; }
      } catch (e) {
        if (++fails >= 5) { clearInterval(timer); window._lnTimer = null; $('#ln-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
      }
    }, 2000);
    window._lnTimer = timer;
  }

  $('#ln-delete').onclick = async () => {
    if (!preview || !preview.count) return;
    const critTxt = preview.criterion === 'expired_days' ? `vencidas há mais de ${preview.days} dias` : CRIT_LABEL[preview.criterion];
    if (!confirm(`Tem certeza? Isso vai APAGAR ${preview.count} linhas (${critTxt}) do XUI, junto com o histórico delas. Não pode ser desfeito.`)) return;
    if (!confirm(`Confirma de novo: apagar ${preview.count} linhas agora?`)) return;
    $('#ln-delete').disabled = true;
    $('#ln-out').innerHTML = '<p class="sub">Apagando em lotes…</p>';
    try {
      const r = await api('/api/tools/lines/delete', { method: 'POST', body: JSON.stringify({ criterion: preview.criterion, days: preview.days }) });
      preview = null;
      $('#ln-delete').classList.add('hidden'); $('#ln-copy').classList.add('hidden');
      pollJob(r.job_id);
    } catch (e) { $('#ln-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#ln-delete').disabled = false; }
  };

  /* ---- Limpeza de revendas ---- */
  const RS_LABEL = { inactive_all: 'desativadas e bloqueadas', disabled: 'desativadas', blocked: 'bloqueadas' };
  const rsCriterion = () => document.querySelector('input[name="rs-criterion"]:checked').value;
  let rsPreview = null;

  async function loadRsStats() {
    $('#rs-stats-out').innerHTML = '<p class="sub">Lendo as revendas…</p>';
    try {
      const r = await api('/api/tools/resellers/stats', { method: 'POST', body: '{}' });
      const c = r.counts || {};
      $('#rs-stats-out').innerHTML = `<div class="totals">
        <div class="total"><div class="num">${r.total}</div><div class="lbl">total de revendas</div></div>
        <div class="total"><div class="num green">${c.ativas || 0}</div><div class="lbl">ativas</div></div>
        <div class="total"><div class="num amber">${c.desativadas || 0}</div><div class="lbl">desativadas</div></div>
        <div class="total"><div class="num">${c.bloqueadas || 0}</div><div class="lbl">bloqueadas</div></div></div>` +
        (r.admins ? `<p class="sub">${r.admins} conta(s) de administrador fora da limpeza, protegidas.</p>` : '');
    } catch (e) { $('#rs-stats-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  $('#rs-stats').onclick = loadRsStats;
  loadRsStats();

  document.querySelectorAll('input[name="rs-criterion"]').forEach(r => r.addEventListener('change', () => {
    rsPreview = null;
    $('#rs-delete').classList.add('hidden'); $('#rs-copy').classList.add('hidden');
    $('#rs-out').innerHTML = '';
  }));

  $('#rs-preview').onclick = async () => {
    rsPreview = null;
    $('#rs-delete').classList.add('hidden'); $('#rs-copy').classList.add('hidden');
    $('#rs-out').innerHTML = '<p class="sub">Verificando…</p>';
    try {
      const r = await api('/api/tools/resellers/preview', { method: 'POST', body: JSON.stringify({ criterion: rsCriterion() }) });
      rsPreview = r;
      if (!r.count) { $('#rs-out').innerHTML = `<div class="msg show">Nenhuma revenda entra nesse critério. Nada seria apagado.</div>`; return; }
      $('#rs-out').innerHTML = `<div class="msg show warn"><b>${r.count}</b> revendas ${esc(RS_LABEL[r.criterion])} seriam apagadas, de um total de <b>${r.total}</b>. Revendas ativas e administradores não entram.<br>` +
        `<b>${r.lines_unlinked}</b> linhas de cliente seriam desvinculadas e <b>mantidas</b> funcionando; <b>${r.subresellers_unlinked}</b> sub-revendas desvinculadas e mantidas.` +
        (r.with_credits ? `<br>Atenção: <b>${r.with_credits}</b> dessas revendas ainda têm crédito (total ${r.credits_total}), que se perde ao apagar.` : '') + `</div>` +
        r.examples.map(e => `<div class="epg-row"><div><div class="title">${esc(e.username)}</div><div class="meta">${esc(e.category)} · ${e.lines} linhas · ${e.subresellers} sub-revendas · crédito ${e.credits} · último acesso: ${esc(e.last_login)}</div></div></div>`).join('') +
        (r.count > r.examples.length ? `<p class="sub">… e mais ${r.count - r.examples.length} revendas (copie a lista para ver todas).</p>` : '');
      $('#rs-delete').classList.remove('hidden'); $('#rs-copy').classList.remove('hidden');
    } catch (e) { $('#rs-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#rs-copy').onclick = async () => {
    if (!rsPreview) return;
    try { await navigator.clipboard.writeText((rsPreview.usernames || []).join('\n')); $('#rs-out').insertAdjacentHTML('beforeend', '<p class="sub">Lista copiada.</p>'); }
    catch (e) { $('#rs-out').insertAdjacentHTML('beforeend', '<p class="sub">Não foi possível copiar automaticamente.</p>'); }
  };

  function renderRsJob(job) {
    const s = JSON.parse(job.summary || '{}');
    const tot = s.total || 0, done = s.processed || 0;
    const pct = tot ? Math.round(done / tot * 100) : (job.status === 'running' ? 0 : 100);
    $('#rs-progress').classList.add('show');
    $('#rs-fill').style.width = pct + '%';
    $('#rs-meta').innerHTML = `<span><b>${done}</b> / ${tot} revendas (${pct}%)</span><span><b>${s.deleted || 0}</b> apagadas</span>`;
    if (job.status !== 'running') {
      $('#rs-abort').classList.add('hidden');
      $('#rs-delete').disabled = false;
      $('#rs-report').innerHTML = (job.status === 'aborted' ? '<div class="msg show warn">Limpeza abortada — o que já foi apagado não volta.</div>' : '') +
        `<div class="msg show ${job.status === 'error' ? 'err' : 'ok'}">Pronto: <b>${s.deleted || 0}</b> revendas apagadas, <b>${s.lines_unlinked || 0}</b> linhas desvinculadas e mantidas, <b>${s.subresellers_unlinked || 0}</b> sub-revendas desvinculadas.</div>` +
        `<div class="actions" style="margin-top:10px"><button class="btn secondary" id="rs-copy-report">Copiar relatório</button><span class="sub" id="rs-copy-report-out"></span></div>`;
      const cp = $('#rs-copy-report');
      if (cp) cp.onclick = async () => {
        try { await navigator.clipboard.writeText(s.report_text || ''); $('#rs-copy-report-out').textContent = 'Relatório copiado.'; }
        catch (e) { $('#rs-copy-report-out').textContent = 'Não foi possível copiar automaticamente.'; }
      };
      loadRsStats();
    }
  }
  function pollRsJob(jobId) {
    if (window._rsTimer) { clearInterval(window._rsTimer); window._rsTimer = null; }
    $('#rs-abort').classList.remove('hidden');
    $('#rs-abort').onclick = async () => {
      if (!confirm('Abortar a limpeza? As revendas já apagadas não voltam.')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#rs-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#rs-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        renderRsJob(job);
        if (job.status !== 'running') { clearInterval(timer); window._rsTimer = null; }
      } catch (e) {
        if (++fails >= 5) { clearInterval(timer); window._rsTimer = null; $('#rs-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
      }
    }, 2000);
    window._rsTimer = timer;
  }

  $('#rs-delete').onclick = async () => {
    if (!rsPreview || !rsPreview.count) return;
    if (!confirm(`Tem certeza? Isso vai APAGAR ${rsPreview.count} revendas (${RS_LABEL[rsPreview.criterion]}) do XUI. As ${rsPreview.lines_unlinked} linhas de cliente delas ficam desvinculadas e funcionando. Não pode ser desfeito.`)) return;
    if (!confirm(`Confirma de novo: apagar ${rsPreview.count} revendas agora?`)) return;
    $('#rs-delete').disabled = true;
    $('#rs-out').innerHTML = '<p class="sub">Apagando em lotes…</p>';
    try {
      const r = await api('/api/tools/resellers/delete', { method: 'POST', body: JSON.stringify({ criterion: rsPreview.criterion }) });
      rsPreview = null;
      $('#rs-delete').classList.add('hidden'); $('#rs-copy').classList.add('hidden');
      pollRsJob(r.job_id);
    } catch (e) { $('#rs-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; $('#rs-delete').disabled = false; }
  };

  // Retoma limpeza em andamento ao abrir a tela.
  try {
    const r = await api('/api/jobs');
    const job = (r.jobs || []).find(j => j.kind === 'lines-cleanup');
    if (job && job.status === 'running') {
      renderJob(job);
      $('#ln-out').innerHTML = '<p class="sub">Limpeza em andamento — retomando o progresso…</p>';
      pollJob(job.id);
    }
    const rsJob = (r.jobs || []).find(j => j.kind === 'resellers-cleanup');
    if (rsJob && rsJob.status === 'running') {
      renderRsJob(rsJob);
      $('#rs-out').innerHTML = '<p class="sub">Limpeza em andamento — retomando o progresso…</p>';
      pollRsJob(rsJob.id);
    }
  } catch (e) { /* sem job anterior */ }
}

/* ---------------- Usuário/senha das fontes ---------------- */
function vCredenciais() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Usuário/senha das fontes</h1>
    <p>Atualiza as credenciais embutidas nos links das fontes (canais e VODs). A senha nunca aparece no log.</p></div>
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><circle cx="8" cy="15" r="4"/><path d="M10.9 12.1L21 2M15 8l3 3"/></svg></span>
    <div><h2>Trocar credenciais</h2><p class="sub">As credenciais antigas são procuradas dentro dos links e trocadas pelas novas</p></div></div></div>
  <div class="form-grid">
    <div class="field"><label>Usuário atual</label><input id="cr-ou" type="text"></div>
    <div class="field"><label>Senha atual</label><input id="cr-op" type="password"></div>
    <div class="field"><label>Novo usuário</label><input id="cr-nu" type="text"></div>
    <div class="field"><label>Nova senha</label><input id="cr-np" type="password"></div>
  </div>
  <div class="actions"><button class="btn primary" id="cr-go">Trocar credenciais</button></div><div id="cr-out"></div></div>`;
  $('#cr-go').onclick = async () => {
    const r = await api('/api/tools/credentials', { method: 'POST', body: JSON.stringify({ old_user: $('#cr-ou').value, old_password: $('#cr-op').value, new_user: $('#cr-nu').value, new_password: $('#cr-np').value }) });
    $('#cr-out').innerHTML = `<p>${r.changed} itens alterados.</p>`;
  };
}

/* ---------------- Trocar capas ---------------- */
async function vCapas() {
  const cats = (await api('/api/categories')).categories;
  const KIND_MAP = { channel: ['live', 'channel'], movie: ['movie'], series: ['series'] };
  const KIND_LABEL = { channel: 'Canais', movie: 'Filmes', series: 'Séries' };
  let type = null, state2 = { cat: null, items: [], selected: new Set() };
  const state = state2;
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Trocar capas</h1>
    <p>Escolha o tipo, depois a categoria, selecione os canais e cole o link da nova capa — a capa nova aparece na prévia abaixo, na frente do canal.</p></div>
  ${stepsHtml(['Escolha o tipo: Canais, Filmes ou Séries.', 'Escolha a categoria na lista e selecione um item, vários ou todos.', 'Cole o link da capa nova — veja a prévia num canal e aplique.'])}
  <div class="panel"><h3>Passo 1 — Escolha o tipo</h3>
  <div class="chips" id="cap-types">${Object.keys(KIND_LABEL).map(k => `<button type="button" class="chip" data-type="${k}">${KIND_LABEL[k]}</button>`).join('')}</div>
  <div id="cap-cat-box" hidden style="margin-top:14px"><div class="field"><label>Categoria</label>
  <select id="cap-cat-sel"><option value="">— Escolha a categoria —</option></select></div></div>
  <div class="cover-work"><div id="cap-channels"><div class="empty">Escolha o tipo e a categoria para ver os itens dela.</div></div>
  <div class="cover-apply panel" id="cap-form" hidden><h3>Passo 2 — Nova capa</h3>
    <p class="sub">Cole o link da capa nova. Ela será aplicada nos itens selecionados.</p>
    <div class="field"><label>Nova capa (link)</label><input id="cap-url" type="url" placeholder="https://.../capa.png"></div>
    <div class="cover-new-preview" id="cap-preview"><div class="cover-tile">?</div><div><div class="file">Prévia da capa nova</div><div class="hint">Cole o link e selecione um item para ver a prévia.</div></div></div>
    <button class="btn primary" id="cap-go">Aplicar nova capa</button>
    <div class="cover-selected-summary" id="cap-summary">Nenhum item selecionado.</div>
    <div id="cap-out"></div></div></div></div>`;
  const updateSummary = () => { const el = $('#cap-summary'); if (el) el.innerHTML = state.selected.size ? `<b>${state.selected.size}</b> item(ns) selecionado(s).` : 'Nenhum item selecionado.'; };
  const updatePreview = () => {
    const url = ($('#cap-url') ? $('#cap-url').value.trim() : '');
    const prev = $('#cap-preview'); if (!prev) return;
    const first = state.items.find(i => state.selected.has(i.id)) || state.items[0];
    if (!url || !first) { prev.innerHTML = `<div class="cover-tile">?</div><div><div class="file">Prévia da capa nova</div><div class="hint">Cole o link e selecione um item para ver a prévia.</div></div>`; return; }
    prev.innerHTML = `<div class="cover-tile"><img src="${esc(url)}" onerror="this.remove()" alt=""></div><div><div class="file">Prévia — ${esc(first.name)}</div><div class="hint">Assim fica a capa nova na frente do canal.</div></div>`;
  };
  const loadItems = async () => {
    $('#cap-channels').innerHTML = '<p class="sub">Carregando itens da categoria…</p>';
    const items = (await api('/api/items?kind=' + type + '&category=' + encodeURIComponent(state.cat) + '&limit=500')).items;
    state.items = items; state.selected = new Set();
    $('#cap-channels').innerHTML = `
    <div class="cover-toolbar"><label class="select-all"><input type="checkbox" id="cap-all"> Selecionar todos</label>
    <span class="cover-count"><b>${items.length}</b> itens em ${esc(state.cat)}</span>
    <input class="search" id="cap-search" type="text" placeholder="Buscar…"></div>
    <div class="item-list">${items.map(i => { const initials = esc(i.name.replace(/[^A-Za-z0-9]/g, '').slice(0, 2).toUpperCase() || '?');
      return `<div class="cover-row" data-id="${i.id}"><input type="checkbox" data-id="${i.id}">
      <div class="cover-tile">${i.icon ? `<img src="${esc(i.icon)}" onerror="this.remove()" alt="">` : initials}</div>
      <div><div class="title">${esc(i.name)}</div><div class="current">${esc(i.icon || 'sem capa')}</div></div>
      <span class="tag same">atual</span></div>`; }).join('') || '<div class="empty">Nenhum item nessa categoria.</div>'}</div>`;
    $('#cap-form').hidden = false; updateSummary(); updatePreview();
    $('#cap-search').oninput = e => {
      const q = e.target.value.toLowerCase();
      document.querySelectorAll('.cover-row').forEach(r => { r.style.display = r.textContent.toLowerCase().includes(q) ? '' : 'none'; });
    };
    const syncRow = cb => {
      const row = cb.closest('.cover-row');
      if (cb.checked) { state.selected.add(+cb.dataset.id); row.classList.add('selected'); } else { state.selected.delete(+cb.dataset.id); row.classList.remove('selected'); }
      updateSummary(); updatePreview();
    };
    document.querySelectorAll('#cap-channels input[type=checkbox][data-id]').forEach(cb => cb.onchange = () => syncRow(cb));
    document.querySelectorAll('.cover-row').forEach(row => row.addEventListener('click', e => {
      if (e.target.tagName === 'INPUT') return;
      const cb = row.querySelector('input[type=checkbox]'); cb.checked = !cb.checked; syncRow(cb);
    }));
    $('#cap-all').onchange = e => { document.querySelectorAll('#cap-channels input[type=checkbox][data-id]').forEach(cb => { cb.checked = e.target.checked; syncRow(cb); }); };
  };
  document.querySelectorAll('#cap-types .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#cap-types .chip').forEach(x => x.classList.remove('active')); ch.classList.add('active');
    type = ch.dataset.type; state.cat = null; state.items = []; state.selected = new Set();
    const list = cats.filter(c => KIND_MAP[type].includes((c.kind || '').toLowerCase()));
    const sel = $('#cap-cat-sel');
    sel.innerHTML = '<option value="">— Escolha a categoria —</option>' + list.map(c => `<option value="${esc(c.name)}">${esc(c.name)}</option>`).join('');
    $('#cap-cat-box').hidden = false;
    $('#cap-channels').innerHTML = '<div class="empty">Escolha a categoria na lista acima.</div>';
    $('#cap-form').hidden = true;
  }));
  $('#cap-cat-sel').onchange = async e => {
    state.cat = e.target.value; if (!state.cat) return;
    await loadItems();
  };
  $('#cap-url').oninput = updatePreview;
  $('#cap-go').onclick = async () => {
    if (!state.selected.size) { $('#cap-out').innerHTML = '<div class="msg show warn">Selecione ao menos um item.</div>'; return; }
    if (!$('#cap-url').value.trim()) { $('#cap-out').innerHTML = '<div class="msg show warn">Cole o link da capa nova.</div>'; return; }
    const r = await api('/api/tools/covers/apply', { method: 'POST', body: JSON.stringify({ ids: [...state.selected], icon: $('#cap-url').value }) });
    $('#cap-out').innerHTML = `<p>${badge('aplicado', 'ok')} ${r.changed} capas trocadas — recarregue a categoria para ver as novas capas.</p>`;
  };
}

/* ---------------- Organizar categorias ---------------- */
/* Ferramenta: escolhe o tipo (Canais/Filmes/Séries), mostra todas as
   categorias daquele tipo numa lista vertical, arrastável (HTML5
   drag-and-drop, sem biblioteca), com botões A a Z / Z a A no topo e
   "Salvar ordem" gravando em streams_categories.cat_order. */
async function vOrganizar() {
  const KIND_LABEL = { channel: 'Canais', movie: 'Filmes', series: 'Séries' };
  let type = null, order = [];
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Organizar categorias</h1>
    <p>Escolha o tipo e arraste as categorias para cima ou para baixo, na ordem que você quiser. Use <strong>A a Z</strong> ou <strong>Z a A</strong> para ordenar de uma vez, e <strong>Salvar ordem</strong> para gravar no XUI One.</p></div>
  ${stepsHtml(['Escolha o tipo: Canais, Filmes ou Séries.', 'Arraste as categorias para cima ou para baixo, ou use A a Z / Z a A.', 'Clique em Salvar ordem para gravar no XUI One.'])}
  <div class="panel"><h3>Passo 1 — Escolha o tipo</h3>
  <div class="chips" id="org-types">${Object.keys(KIND_LABEL).map(k => `<button type="button" class="chip" data-type="${k}">${KIND_LABEL[k]}</button>`).join('')}</div>
  <div id="org-tools" hidden style="margin-top:14px">
    <div class="actions" style="margin:0 0 12px"><button class="btn secondary small" id="org-az">A a Z</button>
    <button class="btn secondary small" id="org-za">Z a A</button>
    <button class="btn primary small" id="org-save">Salvar ordem</button></div>
    <div class="order-list" id="org-list"></div>
    <div id="org-out" style="margin-top:12px"></div></div>
  <div id="org-empty" style="margin-top:14px"><div class="empty">Escolha o tipo para ver as categorias dele.</div></div></div>`;

  function renderList() {
    const el = $('#org-list');
    el.innerHTML = order.map((c, i) => `<div class="order-row" draggable="true" data-idx="${i}">
      <span class="order-handle" title="Arraste para mover">≡</span>
      <span class="order-pos">${i + 1}</span>
      <div class="order-name"><div class="title">${esc(c.name)}</div><div class="meta">${c.items} ${c.items === 1 ? 'item' : 'itens'}${c.is_adult ? ' · adulto' : ''}</div></div>
      <span class="tag same">#${c.cat_order}</span></div>`).join('') || '<div class="empty">Nenhuma categoria desse tipo.</div>';
    el.querySelectorAll('.order-row').forEach(row => {
      row.addEventListener('dragstart', e => {
        e.dataTransfer.setData('text/plain', row.dataset.idx);
        e.dataTransfer.effectAllowed = 'move';
        row.classList.add('dragging');
      });
      row.addEventListener('dragend', () => row.classList.remove('dragging'));
      row.addEventListener('dragover', e => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; row.classList.add('drop-before'); });
      row.addEventListener('dragleave', () => row.classList.remove('drop-before'));
      row.addEventListener('drop', e => {
        e.preventDefault();
        row.classList.remove('drop-before');
        const from = +e.dataTransfer.getData('text/plain');
        const to = +row.dataset.idx;
        if (isNaN(from) || from === to) return;
        const [moved] = order.splice(from, 1);
        order.splice(to, 0, moved);
        renderList();
      });
    });
  }

  async function loadType(t) {
    type = t;
    $('#org-empty').hidden = true;
    $('#org-tools').hidden = false;
    $('#org-out').innerHTML = '';
    $('#org-list').innerHTML = '<p class="sub">Carregando categorias…</p>';
    try {
      const r = await api('/api/tools/categories?kind=' + t);
      order = r.categories || [];
      renderList();
    } catch (e) { $('#org-list').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }

  document.querySelectorAll('#org-types .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#org-types .chip').forEach(x => x.classList.remove('active')); ch.classList.add('active');
    loadType(ch.dataset.type);
  }));
  $('#org-az').onclick = () => { order.sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase(), 'pt-BR')); renderList(); };
  $('#org-za').onclick = () => { order.sort((a, b) => b.name.toLowerCase().localeCompare(a.name.toLowerCase(), 'pt-BR')); renderList(); };
  $('#org-save').onclick = async () => {
    if (!type || !order.length) return;
    $('#org-out').innerHTML = '<p class="sub">Salvando ordem…</p>';
    try {
      const r = await api('/api/tools/categories/order', { method: 'POST', body: JSON.stringify({ kind: type, ids: order.map(c => c.id) }) });
      $('#org-out').innerHTML = `<div class="msg show ok">Ordem salva — ${r.updated} categorias de ${KIND_LABEL[type]} atualizadas no XUI One.</div>`;
    } catch (e) { $('#org-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
}

/* ---------------- Organizar itens ---------------- */
/* Ferramenta: a ordem no aplicativo é a ordem dentro do buquê.
   Passo 1 escolhe o tipo (Canais, Filmes ou Séries); só depois
   aparecem buquê e categoria daquele tipo. Organiza só os itens
   daquela categoria: arrastar, botões subir/descer/topo/fim, ordem
   natural (Premiere Clube, 1, 2... 10) ou A a Z. Salvar grava só
   aquele trecho; as outras categorias ficam onde estavam. */
async function vOrganizarCanais() {
  const KIND_LABEL = { channel: 'Canais', movie: 'Filmes', series: 'Séries' };
  const KIND_SINGULAR = { channel: 'canal', movie: 'filme', series: 'série' };
  const KIND_PLURAL = { channel: 'canais', movie: 'filmes', series: 'séries' };
  let type = null, bouquets = [], categories = [], order = [], undo = null;
  let bouquetId = null, categoryId = null, categoryName = '';
  let tab = 'move', moveCategories = [], moveUndo = null, movePreview = null;
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Organizar itens</h1>
    <p>Escolha o tipo e o buquê, marque as categorias e deixe os itens delas <strong>só naquele buquê</strong>: eles entram no selecionado e saem de todos os outros buquês daquele tipo. Na aba Organizar ordem, você arruma a sequência dos itens de uma categoria dentro do buquê, que é a ordem que o cliente vê no aplicativo.</p></div>
  ${stepsHtml(['Escolha o tipo: Canais, Filmes ou Séries.', 'Escolha o buquê de destino e marque as categorias embaixo.', 'Confira a prévia das entradas e das saídas dos outros buquês e clique em Aplicar. Se não gostar, Desfazer restaura todos os buquês afetados.'])}
  <div class="panel"><h3>Passo 1 — Escolha o tipo</h3>
  <div class="chips" id="oc-types">${Object.keys(KIND_LABEL).map(k => `<button type="button" class="chip" data-type="${k}">${KIND_LABEL[k]}</button>`).join('')}</div>
  <div id="oc-rest" hidden style="margin-top:18px">
    <h3 id="oc-step2">Passo 2 — Buquê de destino</h3>
    <div class="form-grid">
      <div class="field"><label>Buquê</label><select id="oc-bouquet"><option value="">Carregando buquês…</option></select></div>
    </div>
    <div class="chips" id="oc-tabs" style="margin-top:14px">
      <button type="button" class="chip active" data-tab="move">Deixar só neste buquê</button>
      <button type="button" class="chip" data-tab="order">Organizar ordem</button>
    </div>
    <div id="oc-move" hidden style="margin-top:14px">
      <h3>Passo 3 — Marque as categorias</h3>
      <p class="sub" id="oc-move-hint">Exclusivo: os itens das categorias marcadas entram no buquê escolhido e saem de todos os outros buquês deste tipo. Quem já está no buquê não duplica nem muda de posição.</p>
      <div class="form-grid">
        <div class="field"><label>Buscar categoria</label><input id="oc-move-search" type="search" placeholder="Digite para filtrar"></div>
      </div>
      <div class="actions" style="margin:10px 0">
        <button class="btn secondary small" id="oc-move-all">Marcar todas</button>
        <button class="btn secondary small" id="oc-move-none">Desmarcar todas</button>
      </div>
      <div class="check-grid" id="oc-move-cats"></div>
      <div class="actions" style="margin-top:10px">
        <button class="btn secondary small" id="oc-move-preview">Gerar prévia</button>
        <button class="btn primary small" id="oc-move-apply" disabled>Aplicar</button>
        <button class="btn secondary small" id="oc-move-undo" hidden>Desfazer última aplicação</button>
      </div>
      <div id="oc-move-out" style="margin-top:12px"></div>
    </div>
    <div id="oc-order" hidden style="margin-top:14px">
    <div class="form-grid">
      <div class="field"><label>Categoria</label><select id="oc-category" disabled><option value="">Escolha o buquê primeiro</option></select></div>
    </div>
    <div id="oc-tools" hidden style="margin-top:14px">
      <div class="actions" style="margin:0 0 12px">
        <button class="btn secondary small" id="oc-natural">Ordem natural</button>
        <button class="btn secondary small" id="oc-az">A a Z</button>
        <button class="btn primary small" id="oc-save">Salvar ordem</button>
        <button class="btn secondary small" id="oc-undo" hidden>Desfazer última organização</button>
      </div>
      <div class="order-list" id="oc-list"></div>
    </div>
    </div>
    <div id="oc-out" style="margin-top:12px"></div>
    <div id="oc-empty" style="margin-top:14px"><div class="empty">Escolha o buquê para ver as categorias.</div></div>
  </div>
  <div id="oc-type-empty" style="margin-top:14px"><div class="empty">Escolha o tipo para ver os buquês e as categorias dele.</div></div></div>`;

  const out = html => { $('#oc-out').innerHTML = html; };
  function renderUndo() {
    const btn = $('#oc-undo');
    btn.hidden = !undo;
    if (undo) btn.textContent = `Desfazer última organização (${undo.category_name || 'categoria'} · ${undo.bouquet_name}${undo.at ? ' · ' + undo.at : ''})`;
  }
  const moveOut = html => { $('#oc-move-out').innerHTML = html; };
  function renderMoveUndo() {
    const btn = $('#oc-move-undo');
    btn.hidden = !moveUndo;
    if (moveUndo) btn.textContent = `Desfazer última aplicação (${moveUndo.bouquet_name}${moveUndo.at ? ' · ' + moveUndo.at : ''})`;
  }
  function renderTabs() {
    document.querySelectorAll('#oc-tabs .chip').forEach(x =>
      x.classList.toggle('active', x.dataset.tab === tab));
    $('#oc-move').hidden = !(tab === 'move' && bouquetId);
    $('#oc-order').hidden = !(tab === 'order' && bouquetId);
    $('#oc-empty').hidden = !!bouquetId;
  }
  function markedMoveCategories() {
    return [...document.querySelectorAll('.oc-move-cat:checked')]
      .map(x => +x.value);
  }
  function renderMoveCategories() {
    const q = ($('#oc-move-search').value || '').toLowerCase();
    const checked = new Set(markedMoveCategories());
    $('#oc-move-cats').innerHTML = moveCategories
      .filter(c => !q || c.name.toLowerCase().includes(q))
      .map(c => `<label class="check-item"><input type="checkbox" class="oc-move-cat" value="${c.id}" ${checked.has(c.id) ? 'checked' : ''}> ${esc(c.name)} <span class="sub">(${c.total} ${KIND_PLURAL[type]}, ${c.in_bouquet} já no buquê)</span></label>`)
      .join('') || '<span class="sub">Nenhuma categoria encontrada.</span>';
    document.querySelectorAll('.oc-move-cat').forEach(x =>
      x.addEventListener('change', () => {
        movePreview = null; $('#oc-move-apply').disabled = true;
      }));
  }
  async function loadMoveCategories() {
    $('#oc-move-cats').innerHTML = '<p class="sub">Carregando categorias…</p>';
    moveOut('');
    try {
      const r = await api(`/api/tools/organize-channels/bouquet-categories?kind=${type}&bouquet_id=${bouquetId}`);
      moveCategories = r.categories || [];
      moveUndo = r.move_undo || null;
      renderMoveUndo();
      renderMoveCategories();
    } catch (e) { moveOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  }
  function move(from, to) {
    if (to < 0 || to >= order.length || from === to) return;
    const [moved] = order.splice(from, 1);
    order.splice(to, 0, moved);
    renderList();
  }
  function renderList() {
    const el = $('#oc-list');
    el.innerHTML = order.map((c, i) => `<div class="order-row" draggable="true" data-idx="${i}">
      <span class="order-handle" title="Arraste para mover">≡</span>
      <span class="order-pos">${i + 1}</span>
      <div class="order-name"><div class="title">${esc(c.name)}</div></div>
      <span class="order-moves">
        <button type="button" data-move="top" title="Mover para o topo" ${i === 0 ? 'disabled' : ''}>⤒</button>
        <button type="button" data-move="up" title="Subir" ${i === 0 ? 'disabled' : ''}>↑</button>
        <button type="button" data-move="down" title="Descer" ${i === order.length - 1 ? 'disabled' : ''}>↓</button>
        <button type="button" data-move="bottom" title="Mover para o fim" ${i === order.length - 1 ? 'disabled' : ''}>⤓</button>
      </span></div>`).join('') || `<div class="empty">Nenhum ${KIND_SINGULAR[type]} dessa categoria nesse buquê.</div>`;
    el.querySelectorAll('.order-row').forEach(row => {
      const idx = +row.dataset.idx;
      row.querySelectorAll('[data-move]').forEach(btn => btn.addEventListener('click', () => {
        const m = btn.dataset.move;
        move(idx, m === 'top' ? 0 : m === 'bottom' ? order.length - 1 : m === 'up' ? idx - 1 : idx + 1);
      }));
      row.addEventListener('dragstart', e => {
        e.dataTransfer.setData('text/plain', row.dataset.idx);
        e.dataTransfer.effectAllowed = 'move';
        row.classList.add('dragging');
      });
      row.addEventListener('dragend', () => row.classList.remove('dragging'));
      row.addEventListener('dragover', e => { e.preventDefault(); e.dataTransfer.dropEffect = 'move'; row.classList.add('drop-before'); });
      row.addEventListener('dragleave', () => row.classList.remove('drop-before'));
      row.addEventListener('drop', e => {
        e.preventDefault();
        row.classList.remove('drop-before');
        const from = +e.dataTransfer.getData('text/plain');
        if (!isNaN(from)) move(from, idx);
      });
    });
  }
  function naturalKey(name) {
    const norm = String(name || '').normalize('NFKD').replace(/[̀-ͯ]/g, '').toLowerCase().trim();
    const key = [];
    norm.split(/(\d+)/).filter(Boolean).forEach(p => {
      if (/^\d+$/.test(p)) key.push([1, +p, '']);
      else p.split(/\s+/).filter(Boolean).forEach(w => key.push([0, 0, w]));
    });
    return key;
  }
  function compareNatural(a, b) {
    const ka = naturalKey(a.name), kb = naturalKey(b.name);
    for (let i = 0; i < Math.max(ka.length, kb.length); i++) {
      if (!ka[i]) return -1;
      if (!kb[i]) return 1;
      if (ka[i][0] !== kb[i][0]) return ka[i][0] - kb[i][0];
      if (ka[i][1] !== kb[i][1]) return ka[i][1] - kb[i][1];
      const c = ka[i][2].localeCompare(kb[i][2], 'pt-BR');
      if (c) return c;
    }
    return a.id - b.id;
  }
  async function loadCategories() {
    const sel = $('#oc-category');
    sel.disabled = true;
    sel.innerHTML = '<option value="">Carregando categorias…</option>';
    try {
      const r = await api(`/api/tools/organize-channels/channels?kind=${type}&bouquet_id=${bouquetId}`);
      categories = r.categories || [];
      sel.innerHTML = '<option value="">Escolha a categoria</option>' +
        categories.map(c => `<option value="${c.id}">${esc(c.name)} (${c.count})</option>`).join('');
      sel.disabled = false;
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  }
  async function loadItems() {
    $('#oc-empty').hidden = true;
    $('#oc-tools').hidden = false;
    $('#oc-list').innerHTML = `<p class="sub">Carregando ${KIND_PLURAL[type]}…</p>`;
    out('');
    try {
      const r = await api(`/api/tools/organize-channels/channels?kind=${type}&bouquet_id=${bouquetId}&category_id=${categoryId}`);
      order = r.items || r.channels || [];
      undo = r.undo || null;
      renderUndo();
      renderList();
    } catch (e) { $('#oc-list').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  }
  async function loadType(t) {
    type = t;
    bouquetId = null; categoryId = null; categoryName = '';
    categories = []; order = []; undo = null;
    moveCategories = []; moveUndo = null; movePreview = null;
    renderUndo(); renderMoveUndo();
    $('#oc-type-empty').hidden = true;
    $('#oc-rest').hidden = false;
    $('#oc-step2').textContent = `Passo 2 — Buquê de destino dos ${KIND_LABEL[type].toLowerCase()}`;
    renderTabs();
    $('#oc-tools').hidden = true;
    $('#oc-empty').hidden = false;
    $('#oc-empty').innerHTML = `<div class="empty">Escolha o buquê para ver as categorias de ${KIND_PLURAL[type]}.</div>`;
    $('#oc-category').disabled = true;
    $('#oc-category').innerHTML = '<option value="">Escolha o buquê primeiro</option>';
    $('#oc-bouquet').innerHTML = '<option value="">Carregando buquês…</option>';
    out('');
    try {
      const r = await api('/api/tools/organize-channels/overview?kind=' + type);
      bouquets = r.bouquets || [];
      $('#oc-bouquet').innerHTML = '<option value="">Escolha o buquê</option>' +
        bouquets.map(b => `<option value="${b.id}">${esc(b.name)} (${b.count} ${KIND_PLURAL[type]})</option>`).join('');
    } catch (e) {
      $('#oc-bouquet').innerHTML = '<option value="">Não foi possível ler os buquês</option>';
      out(`<div class="msg show err">${esc(e.message)}</div>`);
    }
  }
  document.querySelectorAll('#oc-types .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#oc-types .chip').forEach(x => x.classList.remove('active'));
    ch.classList.add('active');
    loadType(ch.dataset.type);
  }));
  $('#oc-bouquet').onchange = e => {
    bouquetId = e.target.value ? +e.target.value : null;
    categoryId = null; categoryName = ''; undo = null;
    movePreview = null; $('#oc-move-apply').disabled = true;
    renderUndo();
    $('#oc-tools').hidden = true;
    renderTabs();
    if (bouquetId) { loadCategories(); loadMoveCategories(); }
  };
  document.querySelectorAll('#oc-tabs .chip').forEach(ch =>
    ch.addEventListener('click', () => { tab = ch.dataset.tab; renderTabs(); }));
  $('#oc-move-search').addEventListener('input', renderMoveCategories);
  $('#oc-move-all').onclick = () => {
    document.querySelectorAll('.oc-move-cat').forEach(x => x.checked = true);
    movePreview = null; $('#oc-move-apply').disabled = true;
  };
  $('#oc-move-none').onclick = () => {
    document.querySelectorAll('.oc-move-cat').forEach(x => x.checked = false);
    movePreview = null; $('#oc-move-apply').disabled = true;
  };
  $('#oc-move-preview').onclick = async () => {
    const cats = markedMoveCategories();
    if (!cats.length) {
      moveOut('<div class="msg show warn">Marque ao menos uma categoria.</div>'); return;
    }
    moveOut('<p class="sub">Gerando prévia…</p>');
    try {
      movePreview = await api('/api/tools/organize-channels/move-preview', { method: 'POST', body: JSON.stringify({ kind: type, bouquet_id: bouquetId, category_ids: cats }) });
      $('#oc-move-apply').disabled = !(movePreview.entering || movePreview.leaving_total);
      const leaving = (movePreview.leaving_by_bouquet || []).map(b => `${b.count} saem de ${esc(b.name)}`).join('; ');
      moveOut(`<div class="msg show ${movePreview.leaving_total ? 'warn' : 'ok'}">Prévia exclusiva: ${movePreview.entering} ${KIND_PLURAL[type]} entram no buquê ${esc(movePreview.bouquet.name)}; ${movePreview.already_exclusive} já estavam só nele${leaving ? `; ${leaving}` : '; nenhum sai de outro buquê'}. O buquê fica com ${movePreview.total_after} ${KIND_PLURAL[type]}. Nada foi alterado ainda.</div>`);
    } catch (e) { moveOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#oc-move-apply').onclick = async () => {
    if (!movePreview) return;
    moveOut('<p class="sub">Aplicando…</p>');
    try {
      const r = await api('/api/tools/organize-channels/move-apply', { method: 'POST', body: JSON.stringify({ kind: type, bouquet_id: bouquetId, category_ids: markedMoveCategories() }) });
      moveUndo = r.move_undo || moveUndo;
      renderMoveUndo();
      movePreview = null; $('#oc-move-apply').disabled = true;
      moveOut(`<div class="msg show ok">Pronto: ${r.added} ${KIND_PLURAL[type]} entraram no buquê ${esc(r.bouquet_name)}, ${r.leaving_total || 0} saíram de outros buquês. Agora os itens marcados estão só nele. Confira no aplicativo; se não gostar, use Desfazer última aplicação.</div>`);
      loadMoveCategories(); loadCategories();
    } catch (e) { moveOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#oc-move-undo').onclick = async () => {
    if (!confirm('Desfazer a última aplicação e restaurar todos os buquês afetados como estavam antes dela?')) return;
    moveOut('<p class="sub">Desfazendo…</p>');
    try {
      const r = await api('/api/tools/organize-channels/move-undo', { method: 'POST', body: JSON.stringify({ kind: type, bouquet_id: bouquetId }) });
      moveUndo = null; renderMoveUndo();
      moveOut(`<div class="msg show ok">Aplicação desfeita — todos os buquês afetados voltaram como estavam.</div>`);
      loadMoveCategories(); loadCategories();
    } catch (e) { moveOut(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#oc-category').onchange = e => {
    categoryId = e.target.value === '' ? null : +e.target.value;
    const cat = categories.find(c => c.id === categoryId);
    categoryName = cat ? cat.name : '';
    undo = null;
    renderUndo();
    if (categoryId !== null) loadItems();
  };
  $('#oc-natural').onclick = () => { order.sort(compareNatural); renderList(); };
  $('#oc-az').onclick = () => { order.sort((a, b) => a.name.toLowerCase().localeCompare(b.name.toLowerCase(), 'pt-BR')); renderList(); };
  $('#oc-save').onclick = async () => {
    if (!type || bouquetId === null || categoryId === null || !order.length) return;
    out('<p class="sub">Salvando ordem…</p>');
    try {
      const r = await api('/api/tools/organize-channels/order', { method: 'POST', body: JSON.stringify({ kind: type, bouquet_id: bouquetId, category_id: categoryId, category_name: categoryName, ids: order.map(c => c.id) }) });
      undo = r.undo || undo;
      renderUndo();
      out(r.changed
        ? `<div class="msg show ok">Ordem salva no buquê — ${r.changed} ${KIND_PLURAL[type]} mudaram de posição. Confira no aplicativo; se não gostar, use Desfazer.</div>`
        : '<div class="msg show ok">A ordem já estava assim; nada foi alterado.</div>');
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
  $('#oc-undo').onclick = async () => {
    if (!confirm('Desfazer a última organização desse tipo, buquê e categoria e voltar a ordem anterior?')) return;
    out('<p class="sub">Desfazendo…</p>');
    try {
      const r = await api('/api/tools/organize-channels/undo', { method: 'POST', body: JSON.stringify({ kind: type, bouquet_id: bouquetId, category_id: categoryId }) });
      undo = null;
      renderUndo();
      out(`<div class="msg show ok">Organização desfeita — o buquê ${esc(r.bouquet_name)} voltou à ordem anterior.</div>`);
      if (categoryId !== null) loadItems();
    } catch (e) { out(`<div class="msg show err">${esc(e.message)}</div>`); }
  };
}

/* ---------------- Jogos do dia ---------------- */
/* Busca os jogos de hoje na API de jogos (com o canal brasileiro de
   transmissão) e casa cada um com o canal correspondente do XUI;
   cria a categoria ⚽ JOGOS DO DIA com cópias dos canais
   renomeadas para o nome do jogo (com horário), no buquê escolhido.
   Os canais originais nunca são alterados; rodar de novo apaga só as
   cópias anteriores. Capa customizada opcional, salva no painel;
   sem link, as cópias usam a capa padrão do sistema. */
async function vJogos() {
  const SPORTS = [['futebol', 'Futebol'], ['ufc', 'UFC'], ['corrida', 'Corrida'],
    ['volei', 'Vôlei'], ['basquete', 'Basquete'], ['tenis', 'Tênis'], ['outros', 'Outros']];
  const DEFAULT_COVER = '/static/capa-jogos-do-dia.png?v=20261212-capa-branca';
  let bouquets = [], servers = [], leagueOptions = [], cfg = { bouquet: '', cover_url: '', sports: ['futebol'], servers: [], leagues: null, auto_enabled: false, auto_time: '06:00', last_auto: null }, preview = null;
  try {
    const [b, c, s] = await Promise.all([
      api('/api/bouquets').catch(() => ({ bouquets: [] })),
      api('/api/tools/jogos/config').catch(() => ({ config: cfg })),
      api('/api/tools/jogos/servers').catch(() => ({ servers: [] }))
    ]);
    bouquets = b.bouquets || [];
    cfg = c.config || cfg;
    leagueOptions = c.league_options || [];
    servers = s.servers || [];
  } catch (e) { /* a tela abre mesmo assim; o erro aparece ao buscar */ }
  // Sem escolha salva (ou escolha que não existe mais), o principal
  // vem marcado.
  let selectedServerIds = (cfg.servers || []).filter(id => servers.some(s => s.id === id));
  if (!selectedServerIds.length && servers.length) {
    const main = servers.find(s => s.is_main) || servers[0];
    selectedServerIds = [main.id];
  }
  if (!cfg.bouquet || !bouquets.includes(cfg.bouquet)) {
    cfg.bouquet = bouquets.includes('CANAIS') ? 'CANAIS'
      : (bouquets.find(x => /canais/i.test(x)) || bouquets[0] || '');
  }
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Jogos do dia</h1>
    <p>Busca os jogos de hoje na <strong>API de jogos</strong> — jogo, horário, campeonato e canal brasileiro onde passa (Premiere, Globo, SporTV, ESPN e outros) — casa cada jogo com o canal correspondente do seu XUI e cria a categoria <strong>⚽ JOGOS DO DIA</strong> com os canais renomeados para o nome do jogo, para o cliente clicar direto no jogo na hora. Reprise/VT não entra: só jogo de verdade do dia.</p></div>
  ${stepsHtml(['Escolha o buquê onde a categoria de jogos vai entrar, os esportes que entram, em quais servidores os jogos vão rodar e, se quiser, cole o link de uma capa customizada (sem link, vale a capa padrão do sistema).', 'Clique em Buscar jogos do dia e confira a prévia (horário, jogo, canal e esporte).', 'Clique em Criar categoria com os jogos. Os canais originais não são alterados.'])}
  <div class="panel"><h3>Buquê, esportes, servidores e capa</h3>
    <div class="field"><label>Esportes que entram</label>
      <div class="check-grid">
      ${SPORTS.map(([v, label]) => `<label class="check-item"><input type="checkbox" class="jg-sport" value="${v}" ${(cfg.sports || ['futebol']).includes(v) ? 'checked' : ''}> ${label}</label>`).join('')}
      </div></div>
    <div class="field"><label>Ligas/campeonatos que entram (futebol)</label>
      <div class="check-grid">
      ${leagueOptions.map(o => `<label class="check-item"><input type="checkbox" class="jg-league" value="${o.key}" ${!cfg.leagues || cfg.leagues.includes(o.key) ? 'checked' : ''}> ${esc(o.label)}</label>`).join('')}
      </div>
      <p class="sub">Desmarque o que não interessa (ex.: jogo do outro lado do mundo) e aqueles jogos não viram canal. Jogo sem campeonato reconhecido cai em Outros. Vale só para o futebol; os outros esportes seguem a escolha acima. A API cobre futebol, UFC, basquete (NBA) e corrida (Fórmula 1); vôlei, tênis e outros não têm cobertura na API e não trazem jogos.</p></div>
    <div class="field"><label>Servidores onde os jogos vão rodar</label>
      <div class="check-grid">
      ${servers.length ? servers.map(s => `<label class="check-item"><input type="checkbox" class="jg-server" value="${s.id}" ${selectedServerIds.includes(s.id) ? 'checked' : ''}> ${esc(s.name)}${s.is_main ? ' (principal)' : ' (balanceamento)'}${s.enabled ? '' : ' — desabilitado'}</label>`).join('')
        : '<span class="sub">Nenhum servidor lido do XUI — conecte o painel ao XUI One. Sem escolha, os jogos rodam no servidor principal.</span>'}
      </div></div>
    <div class="form-grid">
      <div class="field"><label>Buquê</label>
        <select id="jg-bouquet">${bouquets.map(b => `<option value="${esc(b)}" ${b === cfg.bouquet ? 'selected' : ''}>${esc(b)}</option>`).join('')}</select></div>
      <div class="field wide"><label>Link da capa customizada (opcional)</label>
        <input id="jg-cover" type="url" placeholder="Vazio = capa padrão do sistema" value="${esc(cfg.cover_url || '')}"></div>
    </div>
    <div class="cover-new-preview" id="jg-cover-preview" style="margin-top:12px"></div>
    <p class="sub">Só os esportes marcados entram na busca e na categoria criada — o foco é futebol, já marcado. Os canais dos jogos são criados rodando nos servidores marcados (principal e/ou balanceamentos). Se o link da capa estiver preenchido, os canais dos jogos usam a capa customizada; se tirar o link e deixar vazio, volta a capa padrão do sistema. Buquê, esportes, servidores e capa ficam salvos para a próxima vez.</p>
    <div class="actions">
      <button class="btn primary" id="jg-search">Buscar jogos do dia</button>
      <button class="btn primary" id="jg-apply" disabled>Criar categoria com os jogos</button>
      <button class="btn secondary" id="jg-clear">Limpar jogos criados</button>
    </div>
    <div id="jg-out" style="margin-top:12px"></div>
    <div id="jg-preview" style="margin-top:12px"></div>
  </div>
  <div class="panel" style="margin-top:14px"><h3>Automático</h3>
    <p class="sub">Todo dia, no horário escolhido (horário de Brasília), o painel apaga as cópias anteriores da categoria ⚽ JOGOS DO DIA e recria a lista do dia com o buquê, os esportes, os servidores e a capa salvos acima. Não precisa deixar a página aberta.</p>
    <div class="form-grid"><label class="select-all"><input type="checkbox" id="jg-auto-enabled" ${cfg.auto_enabled ? 'checked' : ''}> Jogos do dia automático ligado</label>
      <div class="field"><label>Horário do dia</label><input id="jg-auto-time" type="time" value="${esc(cfg.auto_time || '06:00')}"></div></div>
    <div id="jg-auto-status" style="margin-top:10px"></div>
    <div class="actions" style="margin-top:10px"><button class="btn secondary" id="jg-auto-save">Salvar automático</button></div>
    <div id="jg-auto-out" style="margin-top:10px"></div>
  </div>`;
  const coverPreview = () => {
    const url = $('#jg-cover').value.trim();
    $('#jg-cover-preview').innerHTML = url
      ? `<div class="cover-tile"><img src="${esc(url)}" onerror="this.remove()" alt=""></div><div><div class="file">Prévia da capa customizada</div><div class="hint">Essa capa vai nos canais dos jogos criados.</div></div>`
      : `<div class="cover-tile"><img src="${DEFAULT_COVER}" alt="Capa padrão dos Jogos do dia"></div><div><div class="file">Prévia da capa padrão do sistema</div><div class="hint">Sem link customizado, essa capa vai nos canais dos jogos criados.</div></div>`;
  };
  coverPreview();
  $('#jg-cover').addEventListener('input', coverPreview);
  const selectedSports = () => [...document.querySelectorAll('.jg-sport:checked')].map(x => x.value);
  const selectedLeagues = () => [...document.querySelectorAll('.jg-league:checked')].map(x => x.value);
  const selectedServers = () => [...document.querySelectorAll('.jg-server:checked')].map(x => Number(x.value));
  const selectedServerNames = () => servers.filter(s => selectedServers().includes(s.id)).map(s => s.name).join(', ');
  const renderAutoStatus = () => {
    const last = cfg.last_auto;
    let lastText = 'Ainda não houve execução automática.';
    if (last && last.date) {
      const [y, m, d] = last.date.split('-');
      const when = `${d}/${m}/${y} às ${last.time || ''}`;
      if (last.status === 'running') lastText = `Última execução automática: ${when} — em andamento.`;
      else if (last.status === 'error') lastText = `Última execução automática: ${when} — erro${last.message ? ': ' + last.message : ''}.`;
      else lastText = `Última execução automática: ${when} — ${last.created || 0} jogos criados.`;
    }
    $('#jg-auto-status').innerHTML = `<div class="msg show ${cfg.auto_enabled ? 'ok' : ''}">${cfg.auto_enabled ? `Automático ligado — todo dia às ${esc(cfg.auto_time || '06:00')} (Brasília).` : 'Automático desligado.'} ${esc(lastText)}</div>`;
  };
  renderAutoStatus();
  const saveCfg = async () => {
    const body = { bouquet: $('#jg-bouquet').value, cover_url: $('#jg-cover').value.trim(), sports: selectedSports(), leagues: selectedLeagues(), servers: selectedServers(), auto_enabled: $('#jg-auto-enabled').checked, auto_time: $('#jg-auto-time').value || '06:00' };
    const r = await api('/api/tools/jogos/config', { method: 'POST', body: JSON.stringify(body) });
    cfg = r.config || { ...cfg, ...body };
    renderAutoStatus();
    return cfg;
  };
  const saveCfgQuiet = () => { saveCfg().catch(() => {}); };
  $('#jg-bouquet').addEventListener('change', saveCfgQuiet);
  $('#jg-cover').addEventListener('change', saveCfgQuiet);
  document.querySelectorAll('.jg-sport').forEach(x => x.addEventListener('change', saveCfgQuiet));
  document.querySelectorAll('.jg-league').forEach(x => x.addEventListener('change', saveCfgQuiet));
  document.querySelectorAll('.jg-server').forEach(x => x.addEventListener('change', saveCfgQuiet));
  $('#jg-auto-save').onclick = async () => {
    try {
      await saveCfg();
      $('#jg-auto-out').innerHTML = `<div class="msg show ok">${cfg.auto_enabled ? `Automático ligado — todo dia às ${esc(cfg.auto_time)} (Brasília), ele apaga as cópias anteriores e recria os jogos do dia.` : 'Automático desligado.'}</div>`;
    } catch (e) { $('#jg-auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#jg-search').onclick = async () => {
    if (!selectedSports().length) { $('#jg-out').innerHTML = '<div class="msg show warn">Marque ao menos um esporte.</div>'; return; }
    if (leagueOptions.length && !selectedLeagues().length) { $('#jg-out').innerHTML = '<div class="msg show warn">Marque ao menos uma liga/campeonato.</div>'; return; }
    if (servers.length && !selectedServers().length) { $('#jg-out').innerHTML = '<div class="msg show warn">Marque ao menos um servidor onde os jogos vão rodar.</div>'; return; }
    $('#jg-out').innerHTML = '<p class="sub">Buscando os jogos de hoje na API e casando com os canais do seu XUI…</p>';
    $('#jg-preview').innerHTML = '';
    $('#jg-apply').disabled = true;
    try {
      await saveCfg();
      preview = await api('/api/tools/jogos/preview', { method: 'POST', body: JSON.stringify({ sports: selectedSports(), leagues: selectedLeagues(), servers: selectedServers() }) });
      const games = preview.games || [];
      const previewServers = (preview.selected_servers || []).map(s => s.name).join(', ') || selectedServerNames();
      const mappable = preview.mappable_games ?? games.filter(g => g.mappable).length;
      $('#jg-out').innerHTML = games.length
        ? `<div class="msg show ok">${games.length} jogos de hoje na API (${esc(preview.date)}); ${mappable} com canal correspondente no seu XUI viram cópia na categoria${preview.unmapped_games ? ` e ${preview.unmapped_games} sem canal no XUI ficam só na lista (não viram cópia)` : ''}.${previewServers ? ` Os jogos serão criados rodando em: ${esc(previewServers)}.` : ''}${preview.existing_copies ? ` Já existem ${preview.existing_copies} cópias criadas — criar de novo apaga só elas e recria a lista.` : ''}${preview.api_stale ? ' A API não respondeu agora; usando a última resposta boa guardada.' : ''}</div>`
        : `<div class="msg show warn">Nenhum jogo dos esportes marcados com transmissão conhecida hoje na API de jogos.${preview.note ? ' ' + esc(preview.note) : ''}</div>`;
      $('#jg-preview').innerHTML = games.length ? `<div class="item-list">${games.map(g => `
        <div class="epg-row"><div><div class="title">${esc(g.display_name)}</div>
        <div class="meta">${esc(g.channel_name)}${g.competition ? ' · ' + esc(g.competition) : ''}${g.mappable ? (g.xui_channel_name && g.xui_channel_name !== g.channel_name ? ' · canal no XUI: ' + esc(g.xui_channel_name) : '') : ' · sem canal correspondente no XUI — não vira cópia'}</div></div>
        <span class="tag same">${esc(g.sport_label || '')}${g.league_label ? ' · ' + esc(g.league_label) : ''}</span></div>`).join('')}</div>` : '';
      $('#jg-apply').disabled = !mappable;
    } catch (e) { $('#jg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#jg-apply').onclick = async () => {
    const mappableCount = preview ? (preview.mappable_games ?? (preview.games || []).filter(g => g.mappable).length) : 0;
    if (!preview || !mappableCount) return;
    const bouquet = $('#jg-bouquet').value;
    if (!confirm(`Criar a categoria ⚽ JOGOS DO DIA com ${mappableCount} jogos no buquê ${bouquet}? Os canais originais não são alterados; cópias anteriores da ferramenta são apagadas e recriadas.`)) return;
    $('#jg-out').innerHTML = '<p class="sub">Criando a categoria com os jogos…</p>';
    try {
      const r = await api('/api/tools/jogos/apply', { method: 'POST', body: JSON.stringify({ bouquet, cover_url: $('#jg-cover').value.trim(), sports: selectedSports(), leagues: selectedLeagues(), servers: selectedServers() }) });
      const appliedServers = (r.servers || []).map(s => s.name).join(', ');
      $('#jg-out').innerHTML = `<div class="msg show ok">${r.created} jogos criados na categoria ${esc(r.category_name)}, no buquê ${esc(r.bouquet)}${appliedServers ? `, rodando em: ${esc(appliedServers)}` : ''}.${r.removed_previous ? ` ${r.removed_previous} cópias anteriores foram removidas.` : ''}</div>`;
      $('#jg-apply').disabled = true;
    } catch (e) { $('#jg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#jg-clear').onclick = async () => {
    if (!confirm('Remover os jogos criados pela ferramenta? Só as cópias da categoria ⚽ JOGOS DO DIA são apagadas; os canais originais ficam como estão.')) return;
    $('#jg-out').innerHTML = '<p class="sub">Removendo os jogos criados…</p>';
    try {
      const r = await api('/api/tools/jogos/clear', { method: 'POST', body: '{}' });
      $('#jg-out').innerHTML = `<div class="msg show ok">${r.removed} cópias removidas.</div>`;
    } catch (e) { $('#jg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
}

/* ---------------- Canal de jogos (programação em vídeo) ---------------- */
async function vCanalJogos() {
  const SPORTS = [['futebol', 'Futebol'], ['ufc', 'UFC'], ['corrida', 'Corrida'],
    ['volei', 'Vôlei'], ['basquete', 'Basquete'], ['tenis', 'Tênis'], ['outros', 'Outros']];
  let cfg = { id: 'principal', channel_name: '⚽ PROGRAMAÇÃO DE HOJE', category: '⚽ JOGOS DO DIA',
    bouquet: '', sports: ['futebol'], leagues: null, auto_enabled: false, auto_time: '06:30',
    banner_seconds: 10, music_enabled: true, music_volume: 35,
    servers: [], video_url: '', last_run: null };
  let bouquets = [], categories = [], servers = [], latestJob = null, videoReady = false;
  let configs = [], leagueOptions = [];
  try {
    const [b, c, cats, srv] = await Promise.all([
      api('/api/bouquets').catch(() => ({ bouquets: [] })),
      api('/api/tools/canal-jogos/config').catch(() => ({})),
      api('/api/categories').catch(() => ({ categories: [] })),
      api('/api/tools/jogos/servers').catch(() => ({ servers: [] }))
    ]);
    bouquets = b.bouquets || [];
    configs = c.configs || (c.config ? [c.config] : []);
    leagueOptions = c.league_options || [];
    // Configuração escolhida (ex.: futebol ou o canal exclusivo de
    // UFC); sem escolha, a primeira.
    cfg = configs.find(x => x.id === window._canalJogosConfigId)
      || configs[0] || c.config || cfg;
    window._canalJogosConfigId = cfg.id;
    latestJob = (c.latest_job && (c.latest_job.summary_parsed || {}).config_id === cfg.id)
      ? c.latest_job : null;
    videoReady = !!cfg.video_ready;
    servers = srv.servers || [];
    categories = (cats.categories || []).filter(x => x.kind === 'live' || x.kind === 'channel').map(x => x.name);
  } catch (e) { /* a tela abre mesmo assim */ }
  if (!cfg.bouquet || !bouquets.includes(cfg.bouquet)) {
    cfg.bouquet = bouquets.includes('CANAIS') ? 'CANAIS'
      : (bouquets.find(x => /canais/i.test(x)) || bouquets[0] || '');
  }
  // Mesma escolha de servidores do Jogos do dia: sem escolha salva
  // (ou escolha que não existe mais), o principal vem marcado.
  let selectedServerIds = (cfg.servers || []).filter(id => servers.some(x => x.id === id));
  if (!selectedServerIds.length && servers.length) {
    const mainSrv = servers.find(x => x.is_main) || servers[0];
    selectedServerIds = [mainSrv.id];
  }
  const last = cfg.last_run;
  const lastText = last && last.date
    ? `Última geração: ${last.date.split('-').reverse().join('/')} às ${esc(last.time || '')} — ${last.status === 'done' ? `${last.games || 0} jogos, vídeo de ${last.duration_seconds || 0}s` : esc(last.status)}${last.message ? ': ' + esc(last.message) : ''}.`
    : 'Ainda não foi gerado nenhum vídeo.';
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Canal de jogos</h1>
    <p>Um canal fixo no seu XUI que fica passando a <strong>programação dos jogos do dia</strong>: o sistema monta um vídeo com um banner por jogo (horário, jogo e canal onde passa), com música de fundo, e o canal aponta sempre para o <strong>mesmo link .mp4</strong> — todo dia só o conteúdo do vídeo muda, o canal não é recriado.</p></div>
  ${stepsHtml(['Escolha nome do canal, categoria, buquê, os esportes e ligas que entram e em qual servidor o canal vai rodar. Dá para ter mais de um canal (ex.: um de futebol e um exclusivo de UFC), cada um com sua categoria e seu link fixo.', 'Clique em Gerar agora para criar o canal e o vídeo de hoje.', 'Ligue o automático no horário que quiser: todo dia ele gera o vídeo novo no mesmo caminho e atualiza o mesmo canal.'])}
  <div class="panel"><h3>Meus canais de programação</h3>
    <div style="display:flex;flex-wrap:wrap;gap:10px;padding:6px 0">
      ${configs.map(x => `<button class="btn ${x.id === cfg.id ? 'primary' : 'secondary'} cj-config-pick" data-id="${esc(x.id)}">${esc(x.channel_name)}</button>`).join('')}
      <button class="btn secondary" id="cj-new">+ Novo canal</button>
      ${configs.length > 1 ? '<button class="btn secondary" id="cj-delete">Excluir esta configuração</button>' : ''}
    </div>
    <p class="sub">Cada canal tem nome, categoria, buquê, esportes, ligas, servidores, horário automático e link fixo próprios. Excluir a configuração não apaga o canal já criado no XUI.</p>
  </div>
  <div class="panel" style="margin-top:14px"><h3>Canal e vídeo — ${esc(cfg.channel_name)}</h3>
    <div class="form-grid">
      <div class="field"><label>Nome do canal</label>
        <input id="cj-name" type="text" value="${esc(cfg.channel_name)}"></div>
      <div class="field"><label>Categoria de destino (escolha ou escreva um nome novo)</label>
        <input id="cj-category" type="text" list="cj-categories" value="${esc(cfg.category)}" placeholder="Ex.: UFC">
        <datalist id="cj-categories">${categories.map(n => `<option value="${esc(n)}">`).join('')}</datalist>
        <p class="sub">Se a categoria não existir no XUI, ela é criada na geração, sem duplicar se já existir.</p></div>
      <div class="field"><label>Buquê</label>
        <select id="cj-bouquet">${bouquets.map(b => `<option value="${esc(b)}" ${b === cfg.bouquet ? 'selected' : ''}>${esc(b)}</option>`).join('')}</select></div>
      <div class="field"><label>Segundos de cada página de jogos</label>
        <input id="cj-banner" type="number" min="5" max="30" value="${esc(cfg.banner_seconds)}"></div>
    </div>
    <div class="field"><label>Esportes que entram</label>
      <div class="check-grid">
      ${SPORTS.map(([v, label]) => `<label class="check-item"><input type="checkbox" class="cj-sport" value="${v}" ${(cfg.sports || ['futebol']).includes(v) ? 'checked' : ''}> ${label}</label>`).join('')}
      </div></div>
    <div class="field"><label>Ligas/campeonatos que entram no vídeo (futebol)</label>
      <div class="check-grid">
      ${leagueOptions.map(o => `<label class="check-item"><input type="checkbox" class="cj-league" value="${o.key}" ${!cfg.leagues || cfg.leagues.includes(o.key) ? 'checked' : ''}> ${esc(o.label)}</label>`).join('')}
      </div>
      <p class="sub">Desmarque o que não interessa e aqueles jogos ficam fora do vídeo. Jogo sem campeonato reconhecido cai em Outros. Vale só para o futebol. A API cobre futebol, UFC, basquete (NBA) e corrida (Fórmula 1); vôlei, tênis e outros não têm cobertura na API e não trazem jogos.</p></div>
    <div class="field"><label>Servidores onde o canal vai rodar</label>
      <div class="check-grid">
      ${servers.length ? servers.map(x => `<label class="check-item"><input type="checkbox" class="cj-server" value="${x.id}" ${selectedServerIds.includes(x.id) ? 'checked' : ''}> ${esc(x.name)}${x.is_main ? ' (principal)' : ' (balanceamento)'}${x.enabled ? '' : ' — desabilitado'}</label>`).join('')
        : '<span class="sub">Nenhum servidor lido do XUI — conecte o painel ao XUI One. Sem escolha, o canal roda no servidor principal.</span>'}
      </div></div>
    <div class="form-grid">
      <label class="select-all"><input type="checkbox" id="cj-music" ${cfg.music_enabled ? 'checked' : ''}> Música de fundo (gerada pelo sistema, sem direitos autorais)</label>
      <div class="field"><label>Volume da música (0–100)</label>
        <input id="cj-volume" type="number" min="0" max="100" value="${esc(cfg.music_volume)}"></div>
    </div>
    <p class="sub">Link fixo do vídeo (é o que fica no canal): <strong>${esc(cfg.video_url || '—')}</strong>${videoReady ? ' · vídeo atual já gerado.' : ' · ainda sem vídeo gerado.'}<br>${lastText}</p>
    <div class="actions">
      <button class="btn secondary" id="cj-save">Salvar configuração</button>
      <button class="btn primary" id="cj-start">Gerar agora</button>
      <button class="btn secondary" id="cj-abort" disabled>Abortar</button>
    </div>
    <div class="progress-wrap" id="cj-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="cj-fill" style="width:0%"></div></div>
      <div class="progress-meta" id="cj-meta"></div><div class="progress-time" id="cj-time"></div></div>
    <div id="cj-out" style="margin-top:12px"></div>
    <div class="log-box hidden" id="cj-log" style="height:200px;margin-top:12px"></div>
  </div>
  <div class="panel" style="margin-top:14px"><h3>Geração automática diária</h3>
    <p class="sub">Todo dia no horário escolhido (horário de Brasília), sem precisar deixar a página aberta, o sistema gera o vídeo com os jogos do dia <strong>no mesmo caminho</strong> e atualiza o mesmo canal. O horário não pode ser o mesmo de outra função automática deste painel.</p>
    <div class="form-grid">
      <label class="select-all"><input type="checkbox" id="cj-auto-enabled" ${cfg.auto_enabled ? 'checked' : ''}> Automático ligado</label>
      <div class="field"><label>Horário</label><input id="cj-auto-time" type="time" value="${esc(cfg.auto_time || '06:30')}"></div>
    </div>
    <div class="actions" style="margin-top:10px"><button class="btn secondary" id="cj-auto-save">Salvar automático</button></div>
    <div id="cj-auto-out" style="margin-top:10px"></div>
  </div>`;
  const selectedSports = () => [...document.querySelectorAll('.cj-sport:checked')].map(x => x.value);
  const selectedLeagues = () => [...document.querySelectorAll('.cj-league:checked')].map(x => x.value);
  const selectedServers = () => [...document.querySelectorAll('.cj-server:checked')].map(x => Number(x.value));
  document.querySelectorAll('.cj-config-pick').forEach(btn => btn.onclick = () => {
    window._canalJogosConfigId = btn.dataset.id;
    vCanalJogos();
  });
  const newBtn = $('#cj-new');
  if (newBtn) newBtn.onclick = async () => {
    const name = prompt('Nome do novo canal (ex.: ⚽ UFC):', '⚽ UFC');
    if (!name || !name.trim()) return;
    const category = prompt('Categoria de destino (pode ser um nome novo, ex.: UFC):',
      name.replace(/[^\p{L}\p{N} ]/gu, '').trim().toUpperCase() || '⚽ JOGOS DO DIA');
    if (category === null) return;
    try {
      const r = await api('/api/tools/canal-jogos/config', { method: 'POST', body: JSON.stringify({
        create: true, channel_name: name.trim(), category: category.trim(),
        bouquet: $('#cj-bouquet').value }) });
      window._canalJogosConfigId = (r.config || {}).id;
      vCanalJogos();
    } catch (e) { $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  const deleteBtn = $('#cj-delete');
  if (deleteBtn) deleteBtn.onclick = async () => {
    if (!confirm(`Excluir a configuração "${cfg.channel_name}"? O canal já criado no XUI e o vídeo ficam como estão.`)) return;
    try {
      await api('/api/tools/canal-jogos/delete', { method: 'POST', body: JSON.stringify({ id: cfg.id }) });
      window._canalJogosConfigId = null;
      vCanalJogos();
    } catch (e) { $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  const saveConfig = async () => {
    if (servers.length && !selectedServers().length) throw new Error('Marque ao menos um servidor onde o canal vai rodar.');
    if (leagueOptions.length && !selectedLeagues().length) throw new Error('Marque ao menos uma liga/campeonato.');
    const r = await api('/api/tools/canal-jogos/config', { method: 'POST', body: JSON.stringify({
      id: cfg.id,
      channel_name: $('#cj-name').value.trim(),
      category: $('#cj-category').value.trim(),
      bouquet: $('#cj-bouquet').value,
      sports: selectedSports(),
      leagues: selectedLeagues(),
      servers: selectedServers(),
      banner_seconds: Number($('#cj-banner').value || 10),
      music_enabled: $('#cj-music').checked,
      music_volume: Number($('#cj-volume').value || 35),
      auto_enabled: $('#cj-auto-enabled').checked,
      auto_time: $('#cj-auto-time').value || '06:30' }) });
    cfg = r.config || cfg;
    return cfg;
  };
  $('#cj-save').onclick = async () => {
    try { await saveConfig(); $('#cj-out').innerHTML = '<div class="msg show ok">Configuração do canal de jogos salva.</div>'; }
    catch (e) { $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#cj-auto-save').onclick = async () => {
    try {
      await saveConfig();
      $('#cj-auto-out').innerHTML = `<div class="msg show ok">${cfg.auto_enabled ? `Automático ligado — todo dia às ${esc(cfg.auto_time)} (Brasília) ele gera o vídeo da programação e atualiza o canal.` : 'Automático desligado.'}</div>`;
    } catch (e) { $('#cj-auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  function renderJob(job) {
    const s = job.summary_parsed || (() => { try { return JSON.parse(job.summary || '{}'); } catch { return {}; } })();
    const running = job.status === 'running';
    $('#cj-start').disabled = running;
    $('#cj-abort').disabled = !running;
    $('#cj-progress').classList.add('show');
    $('#cj-fill').style.width = (s.percent || 0) + '%';
    const bits = [`<span><b>${esc(s.phase_label || job.status)}</b></span>`];
    if (s.games) bits.push(`<span><b>${s.games}</b> jogos</span>`);
    if (s.duration_seconds) bits.push(`<span>vídeo de <b>${s.duration_seconds}s</b></span>`);
    $('#cj-meta').innerHTML = bits.join('');
    $('#cj-time').textContent = s.video_url || '';
    const logEl = $('#cj-log');
    if (s.log && s.log.length) {
      logEl.classList.remove('hidden');
      logEl.innerHTML = s.log.slice(-40).map(line => `<div class="log-line"><span class="log-msg">${esc(line)}</span></div>`).join('');
      logEl.scrollTop = logEl.scrollHeight;
    }
    if (!running) {
      const detail = (s.details || []).slice(-1)[0] || '';
      const cls = job.status === 'done' ? 'ok' : job.status === 'aborted' ? 'warn' : 'err';
      $('#cj-out').innerHTML = `<div class="msg show ${cls}">${esc(detail || s.phase_label || job.status)}</div>`;
    }
    return running;
  }
  function pollJob(jobId) {
    if (window._canalJogosTimer) { clearInterval(window._canalJogosTimer); window._canalJogosTimer = null; }
    $('#cj-abort').onclick = async () => {
      if (!confirm('Abortar a geração do canal de jogos?')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#cj-out').innerHTML = '<p class="sub">Abortando…</p>'; }
      catch (e) { $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        if (!renderJob(job)) { clearInterval(timer); window._canalJogosTimer = null; }
      } catch (e) {
        if (++fails >= 5) {
          clearInterval(timer); window._canalJogosTimer = null;
          $('#cj-start').disabled = false; $('#cj-abort').disabled = true;
          $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
        }
      }
    }, 2000);
    window._canalJogosTimer = timer;
  }
  $('#cj-start').onclick = async () => {
    try {
      await saveConfig();
      $('#cj-start').disabled = true;
      $('#cj-out').innerHTML = '<p class="sub">Gerando o vídeo com a programação de hoje…</p>';
      const r = await api('/api/tools/canal-jogos/start', { method: 'POST', body: JSON.stringify({ config_id: cfg.id }) });
      pollJob(r.job_id);
    } catch (e) {
      $('#cj-start').disabled = false;
      $('#cj-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
    }
  };
  if (latestJob) {
    const running = renderJob(latestJob);
    if (running) {
      $('#cj-out').innerHTML = '<p class="sub">Geração em andamento — retomando o progresso. Pode fechar esta tela, ela continua no servidor.</p>';
      pollJob(latestJob.id);
    }
  }
}

/* ---------------- Renomear em massa ---------------- */
function vRenomear() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Renomear em massa</h1>
    <p>Renomeie muitos nomes de uma vez — por exemplo, trocar <strong>HD por SD</strong> no começo dos nomes. Veja a prévia antes de aplicar.</p></div>
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M17 3a2.8 2.8 0 1 1 4 4L7.5 20.5 2 22l1.5-5.5L17 3z"/></svg></span>
    <div><h2>Trocar texto nos nomes</h2><p class="sub">A prévia mostra antes e depois, sem aplicar nada</p></div></div></div>
  <div class="form-grid">
    <div class="field"><label>Procurar</label><input id="rn-find" type="text" value="HD"></div>
    <div class="field"><label>Substituir por</label><input id="rn-rep" type="text" value="SD"></div>
    <div class="field"><label>Posição</label><select id="rn-pos"><option value="start">No começo do nome</option><option value="any">Em qualquer lugar</option></select></div>
  </div>
  <div class="actions"><button class="btn secondary" id="rn-prev">Pré-visualizar</button><button class="btn primary" id="rn-apply" disabled>Aplicar</button></div>
  <div id="rn-out" style="margin-top:14px"></div></div>`;
  let preview = [];
  $('#rn-prev').onclick = async () => {
    const r = await api('/api/tools/rename/preview', { method: 'POST', body: JSON.stringify({ find: $('#rn-find').value, replace: $('#rn-rep').value, position: $('#rn-pos').value }) });
    preview = r.preview;
    $('#rn-out').innerHTML = preview.length ? `<div class="preview-list">${preview.map(p => `<div class="preview-row"><span class="before">${esc(p.old)}</span><span class="arrow">→</span><span class="after">${esc(p.new)}</span></div>`).join('')}</div>` : '<div class="empty">Nenhum nome corresponde.</div>';
    $('#rn-apply').disabled = !preview.length;
  };
  $('#rn-apply').onclick = async () => {
    const r = await api('/api/tools/rename/apply', { method: 'POST', body: JSON.stringify({ items: preview }) });
    $('#rn-out').innerHTML = `<p>${badge('aplicado', 'ok')} ${r.applied} nomes alterados.</p>`;
  };
}

/* ---------------- Backup de canal ---------------- */
async function vBackup() {
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Backup de canal</h1>
    <p>Leia a lista da fonte nova alugada: os canais existentes ganham o link novo como <strong>backup</strong>, sem trocar o principal e sem criar canal sem correspondência.</p></div>
  ${stepsHtml(['Cole o link da fonte nova alugada.', 'O painel varre os canais do banco e casa por nome.', 'Aplique o backup só nos canais que têm correspondência.'])}
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M12 22s8-4 8-10V5l-8-3-8 3v7c0 6 8 10 8 10z"/><path d="M12 8v6M9 11h6"/></svg></span>
    <div><h2>Fonte nova</h2><p class="sub">Lista M3U da fonte nova, por link</p></div></div></div>
  <div class="field"><label>Link da fonte nova</label><input id="bk-url" type="url" placeholder="https://.../fonte-nova.m3u"></div>
  <div class="actions"><button class="btn primary" id="bk-go">Varrer e casar canais</button></div>
  <div id="bk-out" style="margin-top:14px"></div></div>`;
  $('#bk-go').onclick = async () => {
    $('#bk-out').innerHTML = '<p class="sub">Varrendo…</p>';
    try {
      const r = await api('/api/tools/backup', { method: 'POST', body: JSON.stringify({ url: $('#bk-url').value }) });
      window._bk = r.matches;
      $('#bk-out').innerHTML = `
      <div class="builder-stats">
        <div class="stat"><div class="k">Prontos p/ backup</div><div class="v">${r.matches.length}</div></div>
        <div class="stat"><div class="k">Sem correspondência</div><div class="v">${r.no_match.length}</div><div class="s">não serão criados</div></div>
      </div>
      <div class="item-list">${r.matches.map(m => `<div class="assembled-card"><div class="assembled-head"><div class="assembled-title"><div><div class="title">${esc(m.name)}</div></div></div><span class="tag diff">novo backup</span></div>
        <div class="link-stack">
          <div class="link-line principal"><span class="role">Principal</span><div><div class="src">Atual</div><div class="u">${esc(m.current_main || '')}</div></div></div>
          <div class="link-line new-backup"><span class="role">Backup</span><div><div class="src">Fonte nova</div><div class="u">${esc(m.new_backup)}</div></div></div>
        </div></div>`).join('')}</div>
      <div class="actions"><button class="btn primary" id="bk-apply" style="margin-top:12px">Aplicar backup nos ${r.matches.length} canais</button></div><div id="bk-res"></div>`;
      $('#bk-apply').onclick = async () => { const res = await api('/api/tools/backup/apply', { method: 'POST', body: JSON.stringify({ matches: window._bk }) }); $('#bk-res').innerHTML = `<p>${badge('aplicado', 'ok')} ${res.applied} canais com backup.</p>`; };
    } catch (e) { $('#bk-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
}

/* ---------------- Backup pelo Telegram ---------------- */
async function vBackupTelegram() {
  const WEEKDAYS = [[-1, 'Todo dia'], [0, 'Segunda-feira'], [1, 'Terça-feira'],
    [2, 'Quarta-feira'], [3, 'Quinta-feira'], [4, 'Sexta-feira'],
    [5, 'Sábado'], [6, 'Domingo']];
  let cfg = { configured: false, chat_id: '', token_tail: '',
    auto_enabled: false, auto_time: '03:30', auto_weekday: -1, last_auto: null };
  let latestJob = null;
  try {
    const r = await api('/api/tools/backup-telegram/config');
    cfg = r.config || cfg;
    latestJob = r.latest_job || null;
  } catch (e) { /* a tela abre mesmo assim */ }
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramenta</span>
    <h1>Backup pelo Telegram</h1>
    <p>O sistema gera o backup do <strong>banco de dados do XUI One conectado</strong>, junto com as configurações não sensíveis deste painel, compacta e envia pelo seu bot do Telegram. Se o arquivo passar de <strong>49 MB</strong>, ele é dividido em partes de até 49 MB e enviado em ordem — parte 1 de N, 2 de N… — para funcionar sem Telegram Premium.</p></div>
  ${stepsHtml(['Crie um bot só para backup no @BotFather e salve o token e o chat ID abaixo.', 'Clique em Fazer backup agora e acompanhe a geração e o envio das partes.', 'Guarde os arquivos recebidos no Telegram. Se vier dividido, junte as partes na ordem para voltar ao arquivo original.'])}
  <div class="panel"><h3>Bot de backup</h3>
    <p class="sub">Este bot é <strong>separado</strong> do bot de aviso de sincronia. O token fica guardado criptografado e nunca aparece inteiro aqui. <strong>Não entram no backup:</strong> senha do banco XUI, senha SSH, tokens do Telegram e links M3U com credencial.</p>
    <div class="form-grid">
      <div class="field wide"><label>Token do bot de backup</label>
        <input id="bt-token" type="password" autocomplete="off" placeholder="${cfg.configured ? 'Token salvo (••••' + esc(cfg.token_tail) + ') — preencha só para trocar' : 'Cole o token do @BotFather'}"></div>
      <div class="field"><label>Chat ID</label>
        <input id="bt-chat" type="text" value="${esc(cfg.chat_id || '')}" placeholder="ex.: 123456789"></div>
    </div>
    <p class="sub" id="bt-status">${cfg.configured ? `Bot configurado (token ••••${esc(cfg.token_tail)} · chat ${esc(cfg.chat_id)}). Deixe o token em branco para manter o salvo.` : 'Bot de backup ainda não configurado.'}</p>
    <div class="actions"><button class="btn secondary" id="bt-save">Salvar bot de backup</button>
      <button class="btn secondary" id="bt-test">Testar envio</button></div>
    ${botStepsHtml('Cole o token e o chat ID aqui, salve e teste.')}
    <div id="bt-config-out" style="margin-top:10px"></div>
  </div>
  <div class="panel" style="margin-top:14px"><h3>Fazer backup</h3>
    <p class="sub">Gera o backup agora e envia pelo bot. O andamento continua mesmo se você atualizar ou sair da página. O último arquivo gerado fica guardado aqui para baixar pelo navegador; se o envio falhar, ele <strong>não é apagado</strong>. Esta ferramenta só gera e envia — a restauração não é automática.</p>
    <div class="actions"><button class="btn primary" id="bt-start">Fazer backup agora</button>
      <button class="btn secondary" id="bt-abort" disabled>Abortar backup</button>
      <a class="btn secondary hidden" id="bt-download" href="#" download>Baixar último backup</a></div>
    <div class="progress-wrap" id="bt-progress" style="margin-top:12px"><div class="progress-track"><div class="progress-fill" id="bt-fill" style="width:0%"></div></div>
      <div class="progress-meta" id="bt-meta"></div><div class="progress-time" id="bt-time"></div></div>
    <div id="bt-out" style="margin-top:12px"></div>
    <div class="log-box hidden" id="bt-log" style="height:220px;margin-top:12px"></div>
  </div>
  <div class="panel" style="margin-top:14px"><h3>Backup automático</h3>
    <p class="sub">No dia e horário escolhidos (horário de Brasília), o sistema gera e envia o backup sozinho, sem precisar deixar a página aberta. Se falhar, o erro fica registrado no log.</p>
    <div class="form-grid">
      <label class="select-all"><input type="checkbox" id="bt-auto-enabled" ${cfg.auto_enabled ? 'checked' : ''}> Backup automático ligado</label>
      <div class="field"><label>Dia</label><select id="bt-auto-weekday">
        ${WEEKDAYS.map(([v, label]) => `<option value="${v}" ${Number(cfg.auto_weekday) === v ? 'selected' : ''}>${label}</option>`).join('')}
      </select></div>
      <div class="field"><label>Horário</label><input id="bt-auto-time" type="time" value="${esc(cfg.auto_time || '03:30')}"></div>
    </div>
    <div id="bt-auto-status" style="margin-top:10px"></div>
    <div class="actions" style="margin-top:10px"><button class="btn secondary" id="bt-auto-save">Salvar automático</button></div>
    <div id="bt-auto-out" style="margin-top:10px"></div>
  </div>`;
  const fmtSize = n => {
    let v = Number(n || 0);
    for (const unit of ['B', 'KB', 'MB', 'GB']) {
      if (v < 1024 || unit === 'GB') return v.toFixed(unit === 'B' ? 0 : 1).replace('.0', '') + ' ' + unit;
      v /= 1024;
    }
    return v + ' GB';
  };
  const weekdayLabel = v => (WEEKDAYS.find(([x]) => x === Number(v)) || WEEKDAYS[0])[1].toLowerCase();
  const renderAutoStatus = () => {
    const last = cfg.last_auto;
    let lastText = 'Ainda não houve backup automático.';
    if (last && last.date) {
      const [y, m, d] = last.date.split('-');
      const when = `${d}/${m}/${y} às ${last.time || ''}`;
      if (last.status === 'running') lastText = `Último automático: ${when} — em andamento.`;
      else if (last.status === 'done') lastText = `Último automático: ${when} — concluído.`;
      else lastText = `Último automático: ${when} — ${esc(last.status || 'erro')}${last.message ? ': ' + esc(last.message) : ''}.`;
    }
    $('#bt-auto-status').innerHTML = `<div class="msg show ${cfg.auto_enabled ? 'ok' : ''}">${cfg.auto_enabled ? `Automático ligado — ${weekdayLabel(cfg.auto_weekday)} às ${esc(cfg.auto_time)} (Brasília).` : 'Automático desligado.'} ${lastText}</div>`;
  };
  renderAutoStatus();
  const saveConfig = async () => {
    const r = await api('/api/tools/backup-telegram/config', { method: 'POST', body: JSON.stringify({
      token: $('#bt-token').value.trim(), chat_id: $('#bt-chat').value.trim(),
      auto_enabled: $('#bt-auto-enabled').checked,
      auto_time: $('#bt-auto-time').value || '03:30',
      auto_weekday: Number($('#bt-auto-weekday').value) }) });
    cfg = r.config || cfg;
    $('#bt-token').value = '';
    $('#bt-status').textContent = cfg.configured
      ? `Bot configurado (token ••••${cfg.token_tail} · chat ${cfg.chat_id}). Deixe o token em branco para manter o salvo.`
      : 'Bot de backup ainda não configurado.';
    renderAutoStatus();
    return cfg;
  };
  $('#bt-save').onclick = async () => {
    try { await saveConfig(); $('#bt-config-out').innerHTML = '<div class="msg show ok">Bot de backup salvo.</div>'; }
    catch (e) { $('#bt-config-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#bt-test').onclick = async () => {
    $('#bt-config-out').innerHTML = '<p class="sub">Enviando mensagem de teste…</p>';
    try {
      const r = await api('/api/tools/backup-telegram/test', { method: 'POST', body: JSON.stringify({
        token: $('#bt-token').value.trim(), chat_id: $('#bt-chat').value.trim() }) });
      $('#bt-config-out').innerHTML = `<div class="msg show ok">${esc(r.message)}</div>`;
    } catch (e) { $('#bt-config-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#bt-auto-save').onclick = async () => {
    try {
      await saveConfig();
      $('#bt-auto-out').innerHTML = `<div class="msg show ok">${cfg.auto_enabled ? `Backup automático ligado — ${weekdayLabel(cfg.auto_weekday)} às ${esc(cfg.auto_time)} (Brasília).` : 'Backup automático desligado.'}</div>`;
    } catch (e) { $('#bt-auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  function renderJob(job) {
    const s = job.summary_parsed || (() => { try { return JSON.parse(job.summary || '{}'); } catch { return {}; } })();
    const running = job.status === 'running';
    $('#bt-start').disabled = running;
    $('#bt-abort').disabled = !running;
    $('#bt-progress').classList.add('show');
    $('#bt-fill').style.width = (s.percent || 0) + '%';
    const bits = [`<span><b>${esc(s.phase_label || job.status)}</b></span>`];
    if (s.tables_total) bits.push(`<span><b>${s.tables_done || 0}</b> / ${s.tables_total} tabelas</span>`);
    if (s.rows) bits.push(`<span><b>${Number(s.rows).toLocaleString('pt-BR')}</b> linhas</span>`);
    if (s.current_table && running) bits.push(`<span>tabela <b>${esc(s.current_table)}</b></span>`);
    if (s.size_bytes) bits.push(`<span>arquivo <b>${fmtSize(s.size_bytes)}</b></span>`);
    if (s.parts_total) bits.push(`<span><b>${s.parts_sent || 0}</b> / ${s.parts_total} partes enviadas</span>`);
    $('#bt-meta').innerHTML = bits.join('');
    $('#bt-time').textContent = s.filename ? s.filename : '';
    const logEl = $('#bt-log');
    if (s.log && s.log.length) {
      logEl.classList.remove('hidden');
      logEl.innerHTML = s.log.slice(-40).map(line => `<div class="log-line"><span class="log-msg">${esc(line)}</span></div>`).join('');
      logEl.scrollTop = logEl.scrollHeight;
    }
    const dl = $('#bt-download');
    if (s.download_available) {
      dl.href = '/api/tools/backup-telegram/download/' + encodeURIComponent(job.id);
      dl.classList.remove('hidden');
    } else {
      dl.classList.add('hidden');
    }
    if (!running) {
      const detail = (s.details || []).slice(-1)[0] || '';
      const cls = job.status === 'done' ? 'ok' : job.status === 'aborted' ? 'warn' : 'err';
      $('#bt-out').innerHTML = `<div class="msg show ${cls}">${esc(detail || s.phase_label || job.status)}</div>`;
    }
    return running;
  }
  function pollBackup(jobId) {
    if (window._backupTimer) { clearInterval(window._backupTimer); window._backupTimer = null; }
    $('#bt-abort').onclick = async () => {
      if (!confirm('Abortar o backup em andamento?')) return;
      try { await api('/api/jobs/' + jobId + '/abort', { method: 'POST', body: '{}' }); $('#bt-out').innerHTML = '<p class="sub">Abortando backup…</p>'; }
      catch (e) { $('#bt-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
    };
    let fails = 0;
    const timer = setInterval(async () => {
      try {
        const job = await api('/api/jobs/' + jobId);
        fails = 0;
        if (!renderJob(job)) { clearInterval(timer); window._backupTimer = null; }
      } catch (e) {
        if (++fails >= 5) {
          clearInterval(timer); window._backupTimer = null;
          $('#bt-start').disabled = false; $('#bt-abort').disabled = true;
          $('#bt-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
        }
      }
    }, 2000);
    window._backupTimer = timer;
  }
  $('#bt-start').onclick = async () => {
    try {
      await saveConfig();
      $('#bt-start').disabled = true;
      $('#bt-out').innerHTML = '<p class="sub">Iniciando backup…</p>';
      const r = await api('/api/tools/backup-telegram/start', { method: 'POST', body: '{}' });
      pollBackup(r.job_id);
    } catch (e) {
      $('#bt-start').disabled = false;
      $('#bt-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`;
    }
  };
  if (latestJob) {
    const running = renderJob(latestJob);
    if (running) {
      $('#bt-out').innerHTML = '<p class="sub">Backup em andamento — retomando o progresso…</p>';
      pollBackup(latestJob.id);
    }
  }
}

/* ---------------- Log ---------------- */
async function vLog() {
  const r = await api('/api/logs?limit=200');
  const tagFor = level => ({ info: 'INFO', error: 'ERRO', warn: 'AVISO' }[level] || (level || 'INFO').toUpperCase());
  const clsFor = level => ({ info: 't-info', error: 't-error', warn: 't-warn' }[level] || 't-info');
  main.innerHTML = `
  <div class="view-head"><span class="badge">Acompanhamento</span>
    <h1>Log</h1>
    <p>Andamento das operações, em tempo real — cada linha mostra quando aconteceu e o que foi feito.</p></div>
  <div class="panel"><div class="panel-head"><div class="head-left"><div><h2>Registro de operações</h2><p class="sub">${r.logs.length} registros mais recentes</p></div></div>
  <button class="btn secondary small" id="log-refresh">Atualizar</button></div>
  <div class="log-box">${r.logs.map(l => `<div class="log-line ${clsFor(l.level)}"><span class="log-time">${esc(l.ts)}</span><span class="log-tag">${tagFor(l.level)}</span><span class="log-msg">${esc(l.message)}</span></div>`).join('') || '<div class="log-line"><span class="log-msg">Sem registros ainda.</span></div>'}</div></div>`;
  $('#log-refresh').onclick = () => show('log');
}

/* ---------------- Relatório ---------------- */
async function vRelatorio() {
  const r = await api('/api/jobs');
  const jobs = r.jobs || [];
  const tot = jobs.reduce((a, j) => { try { const s = JSON.parse(j.summary); a.inserted += s.inserted || 0; a.updated += s.updated || 0; a.skipped += s.skipped || 0; } catch {} return a; }, { inserted: 0, updated: 0, skipped: 0 });
  main.innerHTML = `
  <div class="view-head"><span class="badge">Acompanhamento</span>
    <h1>Relatório</h1>
    <p>Relatórios finais das sincronias — o que foi inserido, atualizado e pulado em cada execução.</p></div>
  <div class="totals">
    <div class="total"><div class="num">${jobs.length}</div><div class="lbl">sincronias</div></div>
    <div class="total"><div class="num green">${tot.inserted}</div><div class="lbl">inseridos</div></div>
    <div class="total"><div class="num amber">${tot.updated}</div><div class="lbl">atualizados</div></div>
    <div class="total"><div class="num gray">${tot.skipped}</div><div class="lbl">pulados</div></div>
    <div class="total"><div class="num blue">${jobs.filter(j => j.status === 'done').length}</div><div class="lbl">concluídas</div></div>
  </div>
  <div class="report-grid">${jobs.map(j => { const s = JSON.parse(j.summary); const isTmdb = String(s.kind || '').startsWith('tmdb-'); const isLc = String(s.kind || '').startsWith('linkcheck-'); const lcKind = { 'linkcheck-channel': 'canais', 'linkcheck-movie': 'filmes', 'linkcheck-series': 'séries' }[s.kind] || ''; return `<div class="report-box"><h3>${isTmdb ? 'Correção TMDB — ' + (s.kind === 'tmdb-movie' ? 'filmes' : 'séries') : isLc ? 'Verificação de links — ' + lcKind : esc(s.kind) + ' — ' + esc(j.bouquet || 'todos')}</h3>
  <ul>
    <li><b>${esc(j.status)}</b> ${badge(j.status, j.status === 'done' ? 'ok' : 'warn')}<span class="detail">${esc(j.started_at)}</span></li>
    ${isTmdb
      ? `<li>Total <b>${s.total_all || 0}</b> · com falta <b>${s.missing || 0}</b>${s.kind === 'tmdb-series' ? ` · episódios com falta <b>${s.episodes_missing || 0}</b>` : ''}<span class="detail">verificação antes de corrigir</span></li>
    <li><span class="c-insert">●</span> ${s.corrected || 0} corrigidos · <span class="c-update">●</span> ${s.not_found || 0} não encontrados · <span class="c-skip">●</span> ${s.errors || 0} erros</li>`
      : isLc
      ? `<li>Testados <b>${s.processed || 0}</b> de <b>${s.total || 0}</b>${s.category ? ` · categoria <b>${esc(s.category)}</b>` : ''}<span class="detail">somente leitura, nada alterado</span></li>
    <li><span class="c-insert">●</span> ${(s.counts || {}).ok || 0} OK · <span class="c-update">●</span> ${(s.counts || {}).principal_morto_backup_ok || 0} principal morto, backup OK · <span class="c-skip">●</span> ${(s.counts || {}).morto || 0} mortos</li>`
      : `<li>Lista <b>${s.m3u_qty}</b> · alvo antes <b>${s.target_qty_before}</b><span class="detail">comparação de quantidade antes de sincronizar</span></li>
    <li><span class="c-insert">●</span> ${s.inserted} inseridos · <span class="c-update">●</span> ${s.updated} atualizados · <span class="c-skip">●</span> ${s.skipped} pulados</li>`}
  </ul>
  <div class="actions"><a class="btn small secondary" href="/api/jobs/${esc(j.id)}/report.txt" target="_blank">Baixar relatório (.txt)</a></div></div>`; }).join('') || '<div class="report-box"><p class="none">Nenhuma sincronia registrada ainda.</p></div>'}</div>
  <div class="runs">${jobs.map(j => `<div class="run-row"><span>${esc(j.started_at)} — ${esc(j.bouquet || 'todos')}</span><span>${esc(j.status)}</span></div>`).join('')}</div>`;
}
boot();

/* Sugestões: botão flutuante no canto inferior direito. O cliente
   manda a ideia de funcionalidade e ela chega no administrador;
   aqui ele vê as que já enviou e o andamento de cada uma. */
const SUGGESTION_STATUS = { new: 'Recebida', read: 'Lida', reviewing: 'Em análise', done: 'Feita', discarded: 'Não será feita' };
function suggestionsOpen(open) {
  const box = $('#suggestions-box');
  box.classList.toggle('hidden', !open);
  $('#suggestions-fab').setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open) { $('#suggestions-text').focus(); loadMySuggestions(); }
}
async function loadMySuggestions() {
  try {
    const r = await api('/api/suggestions');
    const list = r.suggestions || [];
    $('#suggestions-history').innerHTML = list.length
      ? `<div class="suggestions-history-title">Suas sugestões enviadas</div>` + list.map(s => `
        <div class="suggestion-item">
          <p>${esc(s.text)}</p>
          <span class="badge">${esc(SUGGESTION_STATUS[s.status] || s.status)}</span>
          <span class="suggestion-when">${s.created_at ? new Date(s.created_at).toLocaleString('pt-BR') : ''}</span>
        </div>`).join('')
      : '';
  } catch { $('#suggestions-history').innerHTML = ''; }
}
$('#suggestions-fab').addEventListener('click', () =>
  suggestionsOpen($('#suggestions-box').classList.contains('hidden')));
$('#suggestions-close').addEventListener('click', () => suggestionsOpen(false));
$('#suggestions-cancel').addEventListener('click', () => suggestionsOpen(false));
$('#suggestions-text').addEventListener('input', e => {
  $('#suggestions-count').textContent = e.target.value.length + '/2000';
});
$('#suggestions-send').addEventListener('click', async () => {
  const text = $('#suggestions-text').value.trim();
  $('#suggestions-error').textContent = '';
  $('#suggestions-ok').classList.add('hidden');
  if (text.length < 3) {
    $('#suggestions-error').textContent = 'Escreva a sua sugestão antes de enviar.';
    return;
  }
  const btn = $('#suggestions-send');
  btn.disabled = true;
  try {
    const r = await api('/api/suggestions', { method: 'POST', body: JSON.stringify({ text }) });
    $('#suggestions-text').value = '';
    $('#suggestions-count').textContent = '0/2000';
    const ok = $('#suggestions-ok');
    ok.textContent = r.message || 'Sugestão enviada. Obrigado!';
    ok.classList.remove('hidden');
    loadMySuggestions();
  } catch (err) {
    $('#suggestions-error').textContent = err.message;
  } finally { btn.disabled = false; }
});
document.addEventListener('keydown', e => {
  if (e.key === 'Escape' && !$('#suggestions-box').classList.contains('hidden'))
    suggestionsOpen(false);
});

/* Novidades: selo com não lidas; abrir mostra o que mudou e
   marcar como lido vale só para este painel. */
async function refreshNewsBadge() {
  try {
    const r = await api('/api/release-notes');
    const badge = $('#news-badge');
    badge.textContent = r.unread || '';
    badge.classList.toggle('hidden', !r.unread);
  } catch { /* selo é só um aviso */ }
}
async function loadNews() {
  const r = await api('/api/release-notes');
  const notes = r.notes || [];
  $('#news-list').innerHTML = notes.length ? notes.map(n => `
    <div class="news-item ${n.read ? '' : 'unread'}">
      <span class="news-when">${n.published_at ? new Date(n.published_at).toLocaleDateString('pt-BR') : ''}${n.read ? '' : ' · novo'}</span>
      <h3>${esc(n.title)}</h3><p>${esc(n.body)}</p>
    </div>`).join('')
    : '<p style="color:var(--muted)">Nenhuma novidade por aqui ainda.</p>';
  const badge = $('#news-badge');
  badge.textContent = r.unread || '';
  badge.classList.toggle('hidden', !r.unread);
}
function newsOpen(open) {
  $('#news-box').classList.toggle('hidden', !open);
  $('#news-btn').setAttribute('aria-expanded', open ? 'true' : 'false');
  if (open) loadNews().catch(() => {});
}
$('#news-btn').addEventListener('click', () =>
  newsOpen($('#news-box').classList.contains('hidden')));
$('#news-close').addEventListener('click', () => newsOpen(false));
$('#news-read-all').addEventListener('click', async () => {
  try {
    await api('/api/release-notes/read', { method: 'POST', body: '{}' });
    await loadNews();
  } catch { /* tenta de novo ao abrir */ }
});

/* ---------------- Pedidos ---------------- */
async function vPedidos() {
  let data, bouquets = [];
  try {
    [data, bouquets] = await Promise.all([
      api('/api/tools/requests'),
      api('/api/bouquets').then(r => r.bouquets || []).catch(() => []),
    ]);
  } catch (e) {
    main.innerHTML = `<div class="panel"><div class="msg show err">${esc(e.message)}</div></div>`;
    return;
  }
  const cfg = data.config || {};
  const fmtDate = iso => iso ? new Date(iso).toLocaleString('pt-BR') : 'nunca';
  const statusLabel = {
    exists: 'Já tinha', added: 'Adicionado', waiting: 'Em espera',
    processing: 'Processando', error: 'Erro ao adicionar',
  };
  const kindLabel = k => k === 'series' ? 'Série' : k === 'movie' ? 'Filme' : '—';
  const sourcesHtml = (data.sources || []).length ? data.sources.map(s => `
    <div class="tool-box" style="margin:0 0 10px">
      <strong>Fonte ${s.position}</strong> · ${esc(s.host || 'sem host')}
      <p class="sub" style="margin:6px 0">
        ${s.last_ok_at ? `${s.movies} filmes · ${s.series} séries (${s.episodes} episódios) · última leitura ${fmtDate(s.last_ok_at)}` : 'Ainda não lida. Use Testar leitura ou Atualizar fontes agora.'}
      </p>
      ${s.last_error ? `<div class="msg show err">Erro na última leitura: ${esc(s.last_error)} O índice anterior foi mantido.</div>` : ''}
      <div class="actions">
        <button class="btn secondary" data-req-test="${s.id}">Testar leitura</button>
        <button class="btn secondary" data-req-del="${s.id}">Remover fonte</button>
      </div>
    </div>`).join('')
    : '<p class="sub">Nenhuma fonte cadastrada ainda. Adicione o link M3U de um fornecedor de VOD abaixo.</p>';
  const requestsHtml = (data.requests || []).length ? `
    <div style="overflow-x:auto"><table>
      <thead><tr><th>Pedido</th><th>Tipo</th><th>Status</th><th>Categoria</th><th>Vezes</th><th>Último pedido</th></tr></thead>
      <tbody>${data.requests.map(r => `<tr>
        <td>${esc(r.matched_title || r.title)}</td>
        <td>${kindLabel(r.kind || r.kind_pref)}</td>
        <td>${esc(statusLabel[r.status] || r.status)}</td>
        <td>${esc(r.category || '—')}</td>
        <td>${r.count}</td>
        <td>${fmtDate(r.updated_at)}</td></tr>`).join('')}
      </tbody></table></div>`
    : '<p class="sub">Nenhum pedido ainda. Quando seu cliente pedir pela página pública, ele aparece aqui.</p>';
  const bouquetOptions = ['', ...bouquets].map(b =>
    `<option value="${esc(b)}" ${b === cfg.bouquet ? 'selected' : ''}>${b ? esc(b) : '(não adicionar a buquê)'}</option>`).join('');
  main.innerHTML = `
  <div class="view-head"><span class="badge">Ferramentas</span>
    <h1>Pedidos</h1>
    <p>Seu cliente entra na página pública de pedidos, digita o filme ou a série que quer e o painel responde na hora: se já estiver no seu catálogo, mostra em qual categoria está; se estiver numa das suas fontes, <strong>adiciona automaticamente</strong> na categoria de pedidos e no buquê escolhido; se não estiver em fonte nenhuma, o pedido fica <strong>em espera</strong> e entra sozinho quando aparecer. Conteúdo adulto nunca entra por pedido público.</p></div>
  ${data.connected ? '' : '<div class="msg show warn">Conecte o painel ao XUI One na tela Conexão para os pedidos poderem ser adicionados.</div>'}
  <div class="panel">
    <div class="tool-box">
      <label class="mv-opt mv-opt-master"><span>Página pública de pedidos ligada</span><span class="mv-switch"><input type="checkbox" id="req-enabled" ${cfg.enabled ? 'checked' : ''}><span class="mv-track"></span></span></label>
      <div class="field" style="margin-top:14px"><label>Link público para o seu cliente</label>
        <div style="display:flex;gap:8px;flex-wrap:wrap">
          <input id="req-public-url" type="text" readonly value="${esc(data.public_url || '')}" style="flex:1;min-width:240px">
          <button class="btn secondary" id="req-copy" type="button">Copiar link</button>
        </div>
        <p class="sub">Com a página desligada, esse link responde que os pedidos estão indisponíveis. O cliente nunca vê suas fontes nem os links delas.</p>
      </div>
      <div style="display:flex;gap:14px;flex-wrap:wrap">
        <div class="field"><label>Atualização diária das fontes</label>
          <input id="req-auto-time" type="time" value="${esc(cfg.auto_time || '05:30')}">
          <p class="sub">Todo dia nesse horário o painel baixa as fontes de novo e recheca os pedidos em espera. Precisa ficar a pelo menos 30 minutos das outras automáticas.</p>
        </div>
        <div class="field"><label>Buquê de destino</label>
          <select id="req-bouquet">${bouquetOptions}</select>
          <p class="sub">Filme pedido entra em <strong>FILMES | PEDIDOS</strong> e série em <strong>SÉRIES | PEDIDOS</strong> (criadas se não existirem), e também neste buquê.</p>
        </div>
      </div>
      <div class="actions">
        <button class="btn" id="req-save">Salvar</button>
        <button class="btn secondary" id="req-refresh">Atualizar fontes agora</button>
      </div>
      <div id="req-msg"></div>
      <div id="req-job"></div>
    </div>
    <div class="tool-box">
      <h3 style="margin-top:0">Fontes de VOD (${(data.sources || []).length} de ${data.max_sources})</h3>
      <p class="sub">Links M3U dos seus fornecedores. Ficam guardados criptografados e nunca aparecem para o cliente. A primeira fonte que tiver o título é a que adiciona.</p>
      ${sourcesHtml}
      <div class="field"><label>Link M3U da nova fonte</label>
        <input id="req-source-url" type="text" placeholder="https://fornecedor.exemplo/get.php?username=...&amp;password=...&amp;type=m3u_plus">
      </div>
      <div class="actions"><button class="btn" id="req-source-add">Adicionar fonte</button></div>
    </div>
    <div class="tool-box">
      <h3 style="margin-top:0">Pedidos recebidos</h3>
      ${requestsHtml}
    </div>
  </div>`;
  const msg = (cls, text) => {
    const el = $('#req-msg');
    if (el) el.innerHTML = `<div class="msg show ${cls}">${esc(text)}</div>`;
  };
  const pollJob = async jobId => {
    const box = $('#req-job');
    for (let i = 0; i < 600; i++) {
      let job;
      try { job = await api('/api/jobs/' + encodeURIComponent(jobId)); }
      catch { return; }
      let summary = {};
      try { summary = JSON.parse(job.summary || '{}'); } catch { summary = {}; }
      if (job.status === 'running') {
        if (box) box.innerHTML = `<div class="msg show warn">Atualizando fontes… ${summary.sources_done || 0} de ${summary.sources_total || '…'} lidas. Pode fechar a tela: continua no servidor.</div>`;
        await new Promise(r => setTimeout(r, 3000));
        continue;
      }
      if (state.view === 'pedidos') await vPedidos();
      const el = $('#req-job');
      if (el) el.innerHTML = job.status === 'done'
        ? `<div class="msg show ok">Fontes atualizadas: ${summary.sources_ok ?? 0} de ${summary.sources_total ?? 0} lidas, ${summary.added ?? 0} pedido(s) adicionado(s).</div>`
        : `<div class="msg show err">${esc(summary.error || 'A atualização falhou. Veja o Log.')}</div>`;
      return;
    }
  };
  $('#req-copy').onclick = async () => {
    const input = $('#req-public-url');
    try { await navigator.clipboard.writeText(input.value); msg('ok', 'Link copiado.'); }
    catch { input.select(); document.execCommand('copy'); msg('ok', 'Link copiado.'); }
  };
  $('#req-save').onclick = async () => {
    try {
      await api('/api/tools/requests/config', { method: 'POST', body: JSON.stringify({
        enabled: $('#req-enabled').checked,
        auto_time: $('#req-auto-time').value,
        bouquet: $('#req-bouquet').value,
      }) });
      msg('ok', 'Pedidos salvos.');
    } catch (e) { if (!e.cancelled) msg('err', e.message); }
  };
  $('#req-refresh').onclick = async () => {
    try {
      const r = await api('/api/tools/requests/refresh', { method: 'POST', body: '{}' });
      msg('warn', 'Atualização das fontes iniciada em segundo plano.');
      pollJob(r.job_id);
    } catch (e) { if (!e.cancelled) msg('err', e.message); }
  };
  $('#req-source-add').onclick = async () => {
    const url = $('#req-source-url').value.trim();
    if (!url) { msg('err', 'Cole o link M3U da fonte.'); return; }
    try {
      await api('/api/tools/requests/sources', { method: 'POST', body: JSON.stringify({ url }) });
      await vPedidos();
      const el = $('#req-msg');
      if (el) el.innerHTML = '<div class="msg show ok">Fonte adicionada. Use Testar leitura para conferir quantos filmes e séries ela tem.</div>';
    } catch (e) { if (!e.cancelled) msg('err', e.message); }
  };
  document.querySelectorAll('[data-req-test]').forEach(btn => {
    btn.onclick = async () => {
      try {
        const r = await api(`/api/tools/requests/sources/${btn.dataset.reqTest}/test`, { method: 'POST', body: '{}' });
        msg('warn', 'Lendo a fonte em segundo plano…');
        pollJob(r.job_id);
      } catch (e) { if (!e.cancelled) msg('err', e.message); }
    };
  });
  document.querySelectorAll('[data-req-del]').forEach(btn => {
    btn.onclick = async () => {
      if (!confirm('Remover esta fonte? O índice dela é apagado; pedidos em espera continuam e podem ser atendidos por outra fonte.')) return;
      try {
        await api(`/api/tools/requests/sources/${btn.dataset.reqDel}/delete`, { method: 'POST', body: '{}' });
        await vPedidos();
      } catch (e) { if (!e.cancelled) msg('err', e.message); }
    };
  });
  if (data.running_job) pollJob(data.running_job);
}
