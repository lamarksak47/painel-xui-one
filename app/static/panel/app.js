/* Painel XUI One — front-end (layout do protótipo sincronizador-de-vods) */
const $ = s => document.querySelector(s);
const main = $('#main');
let state = { view: 'conexao', m3u: null, target: 'local', items: [], cat: null, selected: new Set() };

async function api(path, opts = {}) {
  const r = await fetch(path, { headers: { 'Content-Type': 'application/json' }, ...opts });
  const t = await r.text();
  if (t.trimStart().startsWith('<')) { throw new Error('O painel não conseguiu falar com o banco XUI One. Tente de novo em alguns segundos.'); }
  let j; try { j = JSON.parse(t); } catch { j = { detail: t }; }
  if (!r.ok) throw new Error(j.detail || ('Erro ' + r.status));
  return j;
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
  document.querySelectorAll('.nav-item').forEach(b => b.classList.toggle('active', b.dataset.view === view));
  // Indicador de carregamento imediato: a tela aparece na hora e os
  // dados preenchem em seguida, em vez de ficar parada na tela antiga
  // enquanto o servidor responde.
  main.innerHTML = '<div class="panel"><p class="sub">Carregando…</p></div>';
  ({ conexao: vConexao, servidores: vServidores, filmes: () => vSync('movie'), series: () => vSync('series'), canais: () => vSync('channel'), montar: vMontar, epg: vEpg, links: vLinks, credenciais: vCredenciais, capas: vCapas, organizar: vOrganizar, jogos: vJogos, renomear: vRenomear, backup: vBackup, log: vLog, relatorio: vRelatorio }[view])();
}

function stepsHtml(items) {
  return `<div class="steps"><ol>${items.map((s, i) => `<li><span class="n">${i + 1}</span><span>${s}</span></li>`).join('')}</ol></div>`;
}

/* ---------------- Conexão ---------------- */
async function vConexao() {
  // Em paralelo: antes era um depois do outro, somando o tempo dos dois.
  const [st, conn] = await Promise.all([
    api('/api/status').catch(e => ({ error: e.message })),
    api('/api/connection').catch(() => ({}))
  ]);
  const seal = $('#seal-target'); if (seal) seal.textContent = st.target === 'xui' ? 'XUI One (MySQL)' : 'XUI One — conectar abaixo';
  main.innerHTML = `
  <div class="view-head"><span class="badge">Primeiro passo</span>
    <h1>Conectar na máquina do XUI One</h1>
    <p>Conecte de forma <strong>manual</strong>, informando o IP e os dados do banco, ou de forma <strong>automática</strong>, gerando um código para colar no SSH da máquina. Ao conectar, o painel lê os buquês, as categorias e os <strong>servidores</strong> do XUI One e libera Servidores, a Sincronia e as Ferramentas.</p></div>
  ${stepsHtml(['Conecte o painel ao banco do XUI One (manual ou automática).', 'Leia o link M3U em Filmes, Séries ou Canais e compare com o banco.', 'Sincronize só quando houver diferença de quantidade — o resto fica igual.'])}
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
    <div><h2>Conexão automática (código)</h2><p class="sub">O script cria um usuário e uma senha aleatórios, exclusivos dessa conexão</p></div></div>
    <span class="pill">10 min</span></div>
  <p class="sub">Gere um código, cole no SSH da máquina do XUI One e a conexão é feita direto. Válido por 10 minutos. Não precisa digitar usuário e senha do banco.</p>
  <div class="actions"><button class="btn secondary" id="code-gen">Gerar código</button></div>
  <div id="code-out" style="margin-top:12px"></div></div>
  </div>
  <div class="panel" style="margin-top:14px"><div class="panel-head"><div class="head-left">
    <div><h2>Acesso SSH (para reiniciar servidores)</h2><p class="sub">Opcional. Usado só pelo botão Reiniciar de cada servidor. A senha fica guardada criptografada.</p></div></div>
    <span class="pill ${conn.has_ssh_password ? 'ok' : ''}">${conn.has_ssh_password ? 'Configurado' : 'Não configurado'}</span></div>
  <div class="form-grid">
    <div class="field"><label>Host SSH</label><input id="s-host" type="text" value="${esc(conn.ssh_host || '')}" placeholder="${esc(conn.host || 'IP da máquina do XUI One')}"></div>
    <div class="field"><label>Usuário SSH</label><input id="s-user" type="text" value="${esc(conn.ssh_user || 'root')}"></div>
    <div class="field"><label>Porta SSH</label><input id="s-port" type="number" value="${esc(conn.ssh_port || 22)}"></div>
    <div class="field wide"><label>Senha SSH</label><input id="s-pass" type="password" placeholder="${conn.has_ssh_password ? '•••••• (já salva)' : ''}"></div>
  </div>
  <div class="actions"><button class="btn primary" id="s-save">Salvar acesso SSH</button></div>
  <div class="msg" id="s-result"></div>
  <p class="note">Se o host ficar em branco, o painel usa o IP de cada servidor (o principal usa o host do banco). O reinício executa <b>service xuione restart</b> no servidor escolhido, só depois da sua confirmação.</p></div>`;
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
    const r = await api('/api/connection/code/generate', { method: 'POST' });
    $('#code-out').innerHTML = `<p>Código: <b style="font-size:20px;letter-spacing:2px">${esc(r.code)}</b> (válido até ${esc(r.expires_at)})</p><p class="sub">No SSH da máquina do XUI One, rode:</p><div class="code-box">${esc(r.command)}</div>`;
  };
  $('#s-save').onclick = async () => {
    const box = $('#s-result');
    try {
      await api('/api/connection/ssh', { method: 'POST', body: JSON.stringify({ host: $('#s-host').value, user: $('#s-user').value, port: +$('#s-port').value || 22, password: $('#s-pass').value }) });
      box.className = 'msg show ok'; box.textContent = 'Acesso SSH salvo.';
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

async function vSync(kind) {
  // Buquês + configuração salva em paralelo (antes era um depois do
  // outro, somando o tempo dos dois antes de mostrar a tela).
  const [bq, saved0, tg0] = await Promise.all([
    api('/api/bouquets').catch(() => ({ bouquets: [] })),
    api('/api/sync/config?kind=' + kind).catch(() => ({ config: null })),
    api('/api/telegram').catch(() => null)
  ]);
  const cfg0 = saved0.config || null;
  // Telegram: token e chat ID são compartilhados; o liga/desliga é por tipo.
  const tgCfg = tg0 || { configured: false, chat_id: '', token_tail: '', enabled: {} };
  let tgEnabled = { ...(tgCfg.enabled || {}) };
  state.sync = state.sync || {};
  const S = state.sync[kind] = { url: cfg0?.url || '', data: null, mappings: { ...(cfg0?.mappings || {}) }, selected: new Set(cfg0?.selected || []), bouquet: cfg0?.bouquet || '', source: cfg0?.source || 'm3u', adult: { ...(cfg0?.adult || {}) }, adultBouquet: cfg0?.adult_bouquet || '', xuiAdult: {}, mode: cfg0?.mode === 'fresh' ? 'fresh' : 'update' };
  const adultBqs = (bq.bouquets || []).filter(x => /\+18/.test(x));
  if (!S.adultBouquet) S.adultBouquet = adultBqs.find(x => kind === 'movie' ? /filme/i.test(x) : /s[eé]rie/i.test(x)) || '';
  main.innerHTML = `
  <div class="view-head"><span class="badge">Passo 1 · Ler o link</span>
    <h1>Sincronia — ${syncKindLabel(kind)}</h1>
    <p>Cole o link da lista M3U e clique em <strong>Ler link</strong>. Depois escolha, categoria por categoria, para onde vai cada conteúdo no XUI One, escolha o buquê e o modo da sincronia e clique em <strong>Iniciar sincronia</strong>. A configuração é feita uma só vez e fica salva — só precisa refazer se o link mudar.</p></div>
  ${stepsHtml(['Cole o link M3U e clique em Ler link.', 'Marque as categorias e escolha, em cada linha, a categoria do XUI One para onde vai o conteúdo.', 'Escolha o buquê e o modo da sincronia (atualização ou do zero).', 'Salve a configuração e clique em Iniciar sincronia.'])}
  <div class="panel"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M10 13a5 5 0 0 0 7.5.5l3-3a5 5 0 0 0-7-7l-1.7 1.7"/><path d="M14 11a5 5 0 0 0-7.5-.5l-3 3a5 5 0 0 0 7 7l1.7-1.7"/></svg></span>
    <div><h2>Passo 1 — Ler o link M3U</h2><p class="sub">Somente por link, sem enviar arquivo</p></div></div>
    <span class="pill">${syncKindLabel(kind)}</span></div>
    <div class="field"><label>Link da lista M3U</label><input id="m3u-url" type="url" placeholder="https://exemplo.com/lista.m3u" value="${esc(S.url)}"></div>
    <div class="field"><label>Como quer sincronizar?</label>
      <div class="chips" id="sync-source">
        <button type="button" class="chip ${S.source === 'm3u' ? 'active' : ''}" data-source="m3u">Baixar a lista M3U completa</button>
        <button type="button" class="chip ${S.source === 'api' ? 'active' : ''}" data-source="api">Via API do provedor (item por item)</button>
      </div>
      <p class="sub" style="margin-top:6px">Via API, o painel usa o mesmo link (host, usuário e senha) e puxa os itens um por um pela API do provedor, sem baixar a lista inteira. Em séries, os episódios são buscados na hora da sincronia.</p></div>
    <div class="actions"><button class="btn primary" id="m3u-read">Ler link</button>
    <button class="btn secondary" id="cfg-load">Carregar configuração salva</button></div>
    ${cfg0 ? `<p class="note" style="margin-top:10px">Configuração salva encontrada para este link — ao ler o link, as categorias, o buquê e o mapeamento já vêm preenchidos.</p>` : `<p class="note" style="margin-top:10px">Ainda não há configuração salva para ${syncKindLabel(kind).toLowerCase()} — ela será criada na primeira sincronia.</p>`}
    <div id="m3u-out" style="margin-top:14px"></div></div>
  <div class="panel" style="margin-top:14px"><div class="panel-head"><div class="head-left">
    <span class="icon" aria-hidden="true"><svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round" stroke-linejoin="round"><path d="M21 12a9 9 0 1 1-2.64-6.36"/><path d="M21 3v6h-6"/></svg></span>
    <div><h2>Passo 2 — Categorias e buquê</h2><p class="sub">Marque as categorias e, em cada linha, escolha a categoria do XUI One</p></div></div></div>
    <div id="map-wrap"><div class="empty">Leia o link primeiro para ver as categorias da lista.</div></div>
    <div class="field" style="margin-top:14px"><label>Buquê</label><select id="sync-bouquet">${bq.bouquets.map(x => `<option ${x === S.bouquet ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select></div>
    <div class="chips">${bq.bouquets.map(x => `<span class="chip"><b>${esc(x)}</b></span>`).join('')}</div>
    ${kind !== 'channel' && adultBqs.length ? `<div class="field" style="margin-top:14px"><label>Buquê para categorias adultas</label><select id="sync-adult-bouquet"><option value="">Mesmo buquê principal</option>${adultBqs.map(x => `<option ${x === S.adultBouquet ? 'selected' : ''}>${esc(x)}</option>`).join('')}</select><p class="sub" style="margin-top:6px">Categorias marcadas como Adulto vão somente para este buquê; as demais vão para o buquê principal.</p></div>` : ''}
    <div class="panel" style="margin-top:14px"><h3>Notificação no Telegram</h3>
      <p class="sub">Quando a sincronia terminar, o bot envia o resultado no Telegram. Se não estiver configurado, a sincronia continua normal, sem aviso.</p>
      <label class="select-all"><input type="checkbox" id="tg-enabled" ${tgEnabled[kind] ? 'checked' : ''}> Enviar aviso no Telegram quando esta sincronia terminar</label>
      <div class="field" style="margin-top:10px"><label>Token do bot</label>
        <div style="display:flex;gap:8px"><input id="tg-token" type="password" autocomplete="off" placeholder="Cole o token do bot aqui" style="flex:1"><button type="button" class="btn secondary" id="tg-show">Mostrar</button></div>
        <p class="sub" id="tg-status">${tgCfg.configured ? `Token configurado (••••${esc(tgCfg.token_tail)}) · Chat ID ${esc(tgCfg.chat_id)} — preencha o token só para trocar.` : 'Nenhum bot configurado ainda.'}</p></div>
      <div class="field"><label>Chat ID</label><input id="tg-chat" type="text" autocomplete="off" placeholder="ex.: 123456789 (ou -1001234567890 para grupo/canal)" value="${esc(tgCfg.chat_id || '')}"></div>
      <div class="actions"><button type="button" class="btn secondary" id="tg-save">Salvar bot do Telegram</button>
      <button type="button" class="btn secondary" id="tg-test">Testar envio</button></div>
      <div id="tg-out" style="margin-top:10px"></div>
      <p class="sub" style="margin-top:10px">Como ligar: 1) No Telegram, fale com o <strong>@BotFather</strong> e crie um bot com /newbot — ele devolve o token. 2) Abra o bot e envie qualquer mensagem (ou adicione o bot no grupo/canal). 3) Descubra o chat ID abrindo https://api.telegram.org/botSEU_TOKEN/getUpdates no navegador (procure "chat" com o "id") ou falando com o bot @getmyid_bot. 4) Cole o token e o chat ID aqui, marque a caixa acima e clique em Salvar — depois em Testar envio para conferir.</p></div>
    ${kind !== 'channel' ? `<div class="field" style="margin-top:14px"><label>Passo 3 — Modo da sincronia</label>
    <div class="chips" id="sync-mode">
      <button type="button" class="chip ${S.mode === 'update' ? 'active' : ''}" data-mode="update">Atualização — manter o que já existe</button>
      <button type="button" class="chip chip-danger ${S.mode === 'fresh' ? 'active' : ''}" data-mode="fresh">Do zero — apagar tudo e refazer</button>
    </div>
    <p class="sub" style="margin-top:6px" id="sync-mode-desc"></p></div>` : ''}
    <div class="actions" style="margin-top:14px"><button class="btn secondary" id="cfg-save">Salvar configuração</button>
    <button class="btn primary" id="sync-run" disabled>Iniciar sincronia</button></div>
    <p class="gate-note" id="gate-note" style="margin-top:12px">Leia o link primeiro para liberar a sincronia.</p>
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
    if (S.mode === 'fresh') {
      desc.textContent = `Do zero: apaga TODOS os ${label} do XUI One e TODAS as categorias de ${label}, recria as categorias na ordem da lista e sincroniza tudo de novo. Não pode ser desfeito.`;
      if (run) { run.textContent = 'Iniciar sincronia do zero'; run.classList.add('danger'); }
    } else {
      desc.textContent = 'Atualização: só adiciona o que é novo e atualiza os links mudados — nada é apagado.';
      if (run) { run.textContent = 'Iniciar sincronia'; run.classList.remove('danger'); }
    }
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
    if (saved) { S.mappings = { ...(saved.mappings || {}) }; S.selected = new Set(saved.selected || []); S.bouquet = saved.bouquet || S.bouquet; S.adult = { ...(saved.adult || {}) }; if (saved.adult_bouquet !== undefined) S.adultBouquet = saved.adult_bouquet; if (saved.mode) S.mode = saved.mode === 'fresh' ? 'fresh' : 'update'; }
    updateModeUI();
    if (saved && saved.bouquet) $('#sync-bouquet').value = saved.bouquet;
    const abSel = $('#sync-adult-bouquet');
    if (abSel && saved && saved.adult_bouquet !== undefined) abSel.value = saved.adult_bouquet || '';
    else if (abSel && S.adultBouquet) abSel.value = S.adultBouquet;
    const rows = cats.map(c => {
      const auto = byNorm[normCat(c.name)];
      const cur = S.mappings[c.name];
      const selVal = cur !== undefined ? (cur || '') : (auto || '');
      const checked = S.selected.size ? S.selected.has(c.name) : true;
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
    return `<div class="compare"><h3>Comparação — lista × banco</h3>
      <div class="compare-grid"><span class="ch">Conteúdo</span><span class="ch">Na lista</span><span class="ch">No banco</span><span class="ch">Diferença</span>
      ${rows.map(([name, a, b]) => `<span>${name}</span><span class="num">${a}</span><span class="num">${b}</span><span>${fmtDiff(a - b)}</span>`).join('')}
      </div>
      <div class="verdict ${diff ? 'diff' : 'equal'}">${diff
        ? `Há diferença em ${syncKindLabel(kind).toLowerCase()} (${c[key]} na lista × ${t[targetKey]} no banco) — a sincronia está liberada.`
        : `Sem diferença de quantidade em ${syncKindLabel(kind).toLowerCase()} (${c[key]} = ${t[targetKey]}) — a sincronia fica bloqueada e nada é alterado.`}</div></div>`;
  }

  function applyReadResult(r) {
    renderMapping(r);
    $('#m3u-out').innerHTML = renderCompare(r);
    const c = r.counts, t = r.target_counts;
    const key = { movie: 'movies', series: 'series', channel: 'channels' }[kind];
    const targetKey = { movie: 'movie', series: 'series', channel: 'channel' }[kind];
    const diff = c[key] !== t[targetKey];
    $('#sync-run').disabled = !diff;
    const gn = $('#gate-note');
    gn.className = 'gate-note ' + (diff ? 'ready' : 'equal');
    gn.textContent = diff ? 'Sincronia liberada — confira o mapeamento, salve a configuração e clique em Iniciar sincronia.' : 'Sem diferença — nada será alterado.';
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
        <p class="sub" style="margin-top:10px">Job ${esc(jobId)} — veja o relatório em Acompanhamento.</p></div>`;
    }
    return `<div class="msg show ${job.status === 'aborted' ? 'warn' : 'err'}">${esc(job.status === 'blocked' ? 'Bloqueado pela trava de quantidade — nada foi alterado.' : job.status === 'aborted' ? 'Sincronia abortada — o que já foi processado fica como está.' : 'A sincronia falhou. Veja o Log para o detalhe.')}</div>`;
  }

  function syncMetaHtml(kind, s, total) {
    // Na fase de limpeza (do zero), a barra mostra o que está
    // acontecendo sem inventar números — a limpeza é rápida.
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

  function pollSync(jobId, total) {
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
        if (lg && s.log && s.log.length) {
          const cls = { inserido: 't-insert', atualizado: 't-update', pulado: 't-skip' };
          lg.innerHTML = s.log.slice(-30).reverse().map(e => `<div class="log-line ${cls[e.action] || ''}"><span class="log-tag">${esc(e.action)}</span><span class="log-msg">${esc(e.name)}${e.episodes ? ' (' + (e.episodes === 1 ? '1 ep' : e.episodes + ' eps') + ')' : ''}</span></div>`).join('');
        }
        renderAdded(job, s);
        if (job.status === 'done' || job.status === 'blocked' || job.status === 'error' || job.status === 'aborted') {
          clearInterval(timer); window._syncTimer = null;
          $('#sync-run').disabled = false;
          const _st2 = $('#sync-time'); if (_st2) _st2.textContent = syncTimeHtml(job.started_at, _m.done, _m.tot, true);
          $('#sync-out').innerHTML = renderJobResult(job, s, jobId);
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
    const url = $('#m3u-url').value.trim();
    const bouquet = $('#sync-bouquet').value;
    const abSel = $('#sync-adult-bouquet');
    const adultBouquet = abSel ? abSel.value : '';
    const r = await api('/api/sync/config', { method: 'POST', body: JSON.stringify({ kind, url, bouquet, adult_bouquet: adultBouquet, mappings, adult, selected, source: S.source, mode: S.mode }) });
    S.bouquet = bouquet; S.adultBouquet = adultBouquet;
    return r.config;
  }

  document.querySelectorAll('#sync-source .chip').forEach(ch => ch.addEventListener('click', () => {
    document.querySelectorAll('#sync-source .chip').forEach(x => x.classList.remove('active')); ch.classList.add('active');
    S.source = ch.dataset.source;
  }));
  document.querySelectorAll('#sync-mode .chip').forEach(ch => ch.addEventListener('click', () => {
    S.mode = ch.dataset.mode === 'fresh' ? 'fresh' : 'update';
    updateModeUI();
  }));
  updateModeUI();
  try {
    const ar = await api('/api/auto-sync?kind=' + kind);
    if (ar.config) { $('#auto-enabled').checked = !!ar.config.enabled; $('#auto-time').value = ar.config.time || '03:00'; }
  } catch (e) { /* sem automática salva ainda */ }
  // Telegram: aviso ao fim da sincronia (token/chat compartilhados,
  // liga/desliga por tipo). O token nunca volta cheio do servidor.
  $('#tg-show').onclick = () => {
    const f = $('#tg-token');
    const show = f.type === 'password';
    f.type = show ? 'text' : 'password';
    $('#tg-show').textContent = show ? 'Ocultar' : 'Mostrar';
  };
  $('#tg-save').onclick = async () => {
    try {
      const enabled = { ...tgEnabled, [kind]: $('#tg-enabled').checked };
      const r = await api('/api/telegram', { method: 'POST', body: JSON.stringify({ token: $('#tg-token').value.trim(), chat_id: $('#tg-chat').value.trim(), enabled }) });
      tgEnabled = r.status.enabled || {};
      $('#tg-token').value = '';
      $('#tg-status').textContent = r.status.configured ? `Token configurado (••••${r.status.token_tail}) · Chat ID ${r.status.chat_id} — preencha o token só para trocar.` : 'Token ainda não configurado.';
      $('#tg-out').innerHTML = '<div class="msg show ok">Bot do Telegram salvo.</div>';
    } catch (e) { $('#tg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#tg-test').onclick = async () => {
    $('#tg-out').innerHTML = '<p class="sub">Enviando mensagem de teste…</p>';
    try {
      const r = await api('/api/telegram/test', { method: 'POST', body: JSON.stringify({ token: $('#tg-token').value.trim(), chat_id: $('#tg-chat').value.trim() }) });
      $('#tg-out').innerHTML = `<div class="msg show ok">${esc(r.message)}</div>`;
    } catch (e) { $('#tg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#auto-save').onclick = async () => {
    try {
      const r = await api('/api/auto-sync', { method: 'POST', body: JSON.stringify({ kind, enabled: $('#auto-enabled').checked, time: $('#auto-time').value }) });
      $('#auto-out').innerHTML = '<div class="msg show ok">' + (r.config.enabled ? `Sincronia automática ligada — todo dia às ${esc(r.config.time)} (Brasília).` : 'Sincronia automática desligada.') + '</div>';
    } catch (e) { $('#auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#cfg-load').onclick = async () => {
    try {
      const r = await api('/api/sync/config?kind=' + kind + '&url=' + encodeURIComponent($('#m3u-url').value.trim()));
      if (!r.config) { $('#m3u-out').innerHTML = '<div class="msg show">Nenhuma configuração salva para este link. Leia o link e configure as categorias.</div>'; return; }
      S.mappings = { ...(r.config.mappings || {}) }; S.selected = new Set(r.config.selected || []);
      S.adult = { ...(r.config.adult || {}) };
      if (r.config.mode) { S.mode = r.config.mode === 'fresh' ? 'fresh' : 'update'; updateModeUI(); }
      if (r.config.adult_bouquet !== undefined) S.adultBouquet = r.config.adult_bouquet;
      $('#sync-bouquet').value = r.config.bouquet || $('#sync-bouquet').value;
      const abSel2 = $('#sync-adult-bouquet');
      if (abSel2) abSel2.value = r.config.adult_bouquet || '';
      $('#m3u-out').innerHTML = '<div class="msg show ok">Configuração salva carregada. Clique em Ler link para aplicar o mapeamento às categorias da lista.</div>';
    } catch (e) { $('#m3u-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };

  $('#m3u-read').onclick = async () => {
    const url = $('#m3u-url').value.trim();
    S.url = url;
    $('#m3u-out').innerHTML = '<p class="sub">Lendo a lista inteira…</p>';
    try {
      const r = await api('/api/m3u/read', { method: 'POST', body: JSON.stringify({ url, kind, source: S.source }) });
      state.m3u = r;
      applyReadResult(r);
    } catch (e) { $('#m3u-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };

  $('#cfg-save').onclick = async () => {
    try { await saveConfig(); $('#sync-out').innerHTML = '<div class="msg show ok">Configuração salva — da próxima vez ela já vem preenchida para este link.</div>'; }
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
      $('#sync-out').innerHTML = '<p class="sub">Iniciando sincronia…</p>';
      const abSel3 = $('#sync-adult-bouquet');
      const r = await api('/api/sync/' + kind, { method: 'POST', body: JSON.stringify({ bouquet: $('#sync-bouquet').value, adult_bouquet: abSel3 ? abSel3.value : '', mappings, adult, selected, source: S.source, url: $('#m3u-url').value.trim(), mode: S.mode }) });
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
      $('#sync-out').innerHTML = '<div class="msg show ok">Configuração salva carregada da última leitura — confira o mapeamento e clique em Iniciar sincronia. Só leia o link de novo se a lista mudou.</div>';
    } else if (_mw) {
      _mw.innerHTML = '<div class="empty">Leia o link primeiro para ver as categorias da lista.</div>';
    }
  } catch (e) { if (_mw) _mw.innerHTML = '<div class="empty">Leia o link primeiro para ver as categorias da lista.</div>'; }
  try {
    const jobs = await api('/api/jobs');
    const mine = (jobs.jobs || []).filter(j => j.kind === kind);
    const running = mine.find(j => j.status === 'running');
    if (running) {
      const s = JSON.parse(running.summary || '{}');
      $('#sync-run').disabled = true;
      $('#sync-out').innerHTML = '<p class="sub">Sincronia em andamento — retomando o progresso…</p>';
      pollSync(running.id, s.total || 0);
    } else if (mine.length) {
      const last = mine[0];
      if (['done', 'aborted', 'error', 'blocked'].includes(last.status)) {
        const s = JSON.parse(last.summary || '{}');
        const _m = syncMetaHtml(kind, s, 0);
        const pw = $('#sync-progress'); pw.classList.add('show');
        $('#sync-fill').style.width = _m.pct + '%';
        $('#sync-meta').innerHTML = _m.html;
        const _st3 = $('#sync-time'); if (_st3) _st3.textContent = syncTimeHtml(last.started_at, _m.done, _m.tot, true);
        const lp2 = $('#sync-log-panel'); if (lp2) lp2.hidden = false;
        const lg2 = $('#sync-log');
        if (lg2 && s.log && s.log.length) {
          const cls = { inserido: 't-insert', atualizado: 't-update', pulado: 't-skip' };
          lg2.innerHTML = s.log.slice(-30).reverse().map(e => `<div class="log-line ${cls[e.action] || ''}"><span class="log-tag">${esc(e.action)}</span><span class="log-msg">${esc(e.name)}${e.episodes ? ' (' + (e.episodes === 1 ? '1 ep' : e.episodes + ' eps') + ')' : ''}</span></div>`).join('');
        }
        $('#sync-out').innerHTML = renderJobResult(last, s, last.id);
        renderAdded(last, s);
      }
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

/* ---------------- Jogos do dia ---------------- */
/* Lê os canais de esporte do XUI e a programação de hoje do EPG que já
   está no SQL; cria a categoria ⚽ JOGOS DO DIA com cópias dos canais
   renomeadas para o nome do jogo (com horário), no buquê escolhido.
   Os canais originais nunca são alterados; rodar de novo apaga só as
   cópias anteriores. Capa personalizada opcional, salva no painel. */
async function vJogos() {
  const SPORTS = [['futebol', 'Futebol'], ['ufc', 'UFC'], ['corrida', 'Corrida'],
    ['volei', 'Vôlei'], ['basquete', 'Basquete'], ['tenis', 'Tênis'], ['outros', 'Outros']];
  let bouquets = [], servers = [], cfg = { bouquet: '', cover_url: '', sports: ['futebol'], servers: [], auto_enabled: false, auto_time: '06:00', last_auto: null }, preview = null;
  try {
    const [b, c, s] = await Promise.all([
      api('/api/bouquets').catch(() => ({ bouquets: [] })),
      api('/api/tools/jogos/config').catch(() => ({ config: cfg })),
      api('/api/tools/jogos/servers').catch(() => ({ servers: [] }))
    ]);
    bouquets = b.bouquets || [];
    cfg = c.config || cfg;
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
    <p>Reconhece os canais de esporte (Premiere, Globo, SporTV, ESPN, pay-per-views e outros), busca os jogos de hoje no EPG que já está no XUI e cria a categoria <strong>⚽ JOGOS DO DIA</strong> com os canais renomeados para o nome do jogo, para o cliente clicar direto no jogo na hora.</p></div>
  ${stepsHtml(['Escolha o buquê onde a categoria de jogos vai entrar, os esportes que entram, em quais servidores os jogos vão rodar e, se quiser, cole o link da capa personalizada.', 'Clique em Buscar jogos do dia e confira a prévia (horário, jogo, canal e esporte).', 'Clique em Criar categoria com os jogos. Os canais originais não são alterados.'])}
  <div class="panel"><h3>Buquê, esportes, servidores e capa</h3>
    <div class="field"><label>Esportes que entram</label>
      <div style="display:flex;flex-wrap:wrap;gap:14px;padding:6px 0">
      ${SPORTS.map(([v, label]) => `<label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" class="jg-sport" value="${v}" style="width:20px;height:20px;flex:0 0 auto;accent-color:var(--accent);cursor:pointer;margin:0" ${(cfg.sports || ['futebol']).includes(v) ? 'checked' : ''}> ${label}</label>`).join('')}
      </div></div>
    <div class="field"><label>Servidores onde os jogos vão rodar</label>
      <div style="display:flex;flex-wrap:wrap;gap:14px;padding:6px 0">
      ${servers.length ? servers.map(s => `<label style="display:flex;align-items:center;gap:6px;cursor:pointer"><input type="checkbox" class="jg-server" value="${s.id}" style="width:20px;height:20px;flex:0 0 auto;accent-color:var(--accent);cursor:pointer;margin:0" ${selectedServerIds.includes(s.id) ? 'checked' : ''}> ${esc(s.name)}${s.is_main ? ' (principal)' : ' (balanceamento)'}${s.enabled ? '' : ' — desabilitado'}</label>`).join('')
        : '<span class="sub">Nenhum servidor lido do XUI — conecte o painel ao XUI One. Sem escolha, os jogos rodam no servidor principal.</span>'}
      </div></div>
    <div class="form-grid">
      <div class="field"><label>Buquê</label>
        <select id="jg-bouquet">${bouquets.map(b => `<option value="${esc(b)}" ${b === cfg.bouquet ? 'selected' : ''}>${esc(b)}</option>`).join('')}</select></div>
      <div class="field wide"><label>Link da capa personalizada (opcional)</label>
        <input id="jg-cover" type="url" placeholder="https://.../capa.png" value="${esc(cfg.cover_url || '')}"></div>
    </div>
    <div class="cover-new-preview" id="jg-cover-preview" style="margin-top:12px"></div>
    <p class="sub">Só os esportes marcados entram na busca e na categoria criada — o foco é futebol, já marcado. Os canais dos jogos são criados rodando nos servidores marcados (principal e/ou balanceamentos). Se o link da capa estiver preenchido, os canais dos jogos usam essa capa; vazio, mantém a capa do canal original. Buquê, esportes, servidores e capa ficam salvos para a próxima vez.</p>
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
      ? `<div class="cover-tile"><img src="${esc(url)}" onerror="this.remove()" alt=""></div><div><div class="file">Prévia da capa personalizada</div><div class="hint">Essa capa vai nos canais dos jogos criados.</div></div>`
      : `<div class="cover-tile">⚽</div><div><div class="file">Sem capa personalizada</div><div class="hint">Os canais dos jogos mantêm a capa do canal original.</div></div>`;
  };
  coverPreview();
  $('#jg-cover').addEventListener('input', coverPreview);
  const selectedSports = () => [...document.querySelectorAll('.jg-sport:checked')].map(x => x.value);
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
    const body = { bouquet: $('#jg-bouquet').value, cover_url: $('#jg-cover').value.trim(), sports: selectedSports(), servers: selectedServers(), auto_enabled: $('#jg-auto-enabled').checked, auto_time: $('#jg-auto-time').value || '06:00' };
    const r = await api('/api/tools/jogos/config', { method: 'POST', body: JSON.stringify(body) });
    cfg = r.config || { ...cfg, ...body };
    renderAutoStatus();
    return cfg;
  };
  const saveCfgQuiet = () => { saveCfg().catch(() => {}); };
  $('#jg-bouquet').addEventListener('change', saveCfgQuiet);
  $('#jg-cover').addEventListener('change', saveCfgQuiet);
  document.querySelectorAll('.jg-sport').forEach(x => x.addEventListener('change', saveCfgQuiet));
  document.querySelectorAll('.jg-server').forEach(x => x.addEventListener('change', saveCfgQuiet));
  $('#jg-auto-save').onclick = async () => {
    try {
      await saveCfg();
      $('#jg-auto-out').innerHTML = `<div class="msg show ok">${cfg.auto_enabled ? `Automático ligado — todo dia às ${esc(cfg.auto_time)} (Brasília), ele apaga as cópias anteriores e recria os jogos do dia.` : 'Automático desligado.'}</div>`;
    } catch (e) { $('#jg-auto-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#jg-search').onclick = async () => {
    if (!selectedSports().length) { $('#jg-out').innerHTML = '<div class="msg show warn">Marque ao menos um esporte.</div>'; return; }
    if (servers.length && !selectedServers().length) { $('#jg-out').innerHTML = '<div class="msg show warn">Marque ao menos um servidor onde os jogos vão rodar.</div>'; return; }
    $('#jg-out').innerHTML = '<p class="sub">Lendo os canais de esporte e a programação de hoje…</p>';
    $('#jg-preview').innerHTML = '';
    $('#jg-apply').disabled = true;
    try {
      await saveCfg();
      preview = await api('/api/tools/jogos/preview', { method: 'POST', body: JSON.stringify({ sports: selectedSports(), servers: selectedServers() }) });
      const games = preview.games || [];
      const previewServers = (preview.selected_servers || []).map(s => s.name).join(', ') || selectedServerNames();
      $('#jg-out').innerHTML = games.length
        ? `<div class="msg show ok">${games.length} jogos encontrados hoje (${esc(preview.date)}), em ${preview.sports_channels} canais de esporte reconhecidos.${previewServers ? ` Os jogos serão criados rodando em: ${esc(previewServers)}.` : ''}${preview.existing_copies ? ` Já existem ${preview.existing_copies} cópias criadas — criar de novo apaga só elas e recria a lista.` : ''}</div>`
        : `<div class="msg show warn">Nenhum jogo dos esportes marcados foi detectado hoje no EPG do XUI. Guias genéricos de Premiere/PPV sem título de jogo não geram itens.</div>`;
      $('#jg-preview').innerHTML = games.length ? `<div class="item-list">${games.map(g => `
        <div class="epg-row"><div><div class="title">${esc(g.display_name)}</div>
        <div class="meta">${esc(g.channel_name)}${g.category ? ' · ' + esc(g.category) : ''}</div></div>
        <span class="tag same">${esc(g.sport_label || '')}</span></div>`).join('')}</div>` : '';
      $('#jg-apply').disabled = !games.length;
    } catch (e) { $('#jg-out').innerHTML = `<div class="msg show err">${esc(e.message)}</div>`; }
  };
  $('#jg-apply').onclick = async () => {
    if (!preview || !(preview.games || []).length) return;
    const bouquet = $('#jg-bouquet').value;
    if (!confirm(`Criar a categoria ⚽ JOGOS DO DIA com ${preview.games.length} jogos no buquê ${bouquet}? Os canais originais não são alterados; cópias anteriores da ferramenta são apagadas e recriadas.`)) return;
    $('#jg-out').innerHTML = '<p class="sub">Criando a categoria com os jogos…</p>';
    try {
      const r = await api('/api/tools/jogos/apply', { method: 'POST', body: JSON.stringify({ bouquet, cover_url: $('#jg-cover').value.trim(), sports: selectedSports(), servers: selectedServers() }) });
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
  <div class="report-grid">${jobs.map(j => { const s = JSON.parse(j.summary); return `<div class="report-box"><h3>${esc(s.kind)} — ${esc(j.bouquet || 'todos')}</h3>
  <ul>
    <li><b>${esc(j.status)}</b> ${badge(j.status, j.status === 'done' ? 'ok' : 'warn')}<span class="detail">${esc(j.started_at)}</span></li>
    <li>Lista <b>${s.m3u_qty}</b> · alvo antes <b>${s.target_qty_before}</b><span class="detail">comparação de quantidade antes de sincronizar</span></li>
    <li><span class="c-insert">●</span> ${s.inserted} inseridos · <span class="c-update">●</span> ${s.updated} atualizados · <span class="c-skip">●</span> ${s.skipped} pulados</li>
  </ul>
  <div class="actions"><a class="btn small secondary" href="/api/jobs/${esc(j.id)}/report.txt" target="_blank">Baixar relatório (.txt)</a></div></div>`; }).join('') || '<div class="report-box"><p class="none">Nenhuma sincronia registrada ainda.</p></div>'}</div>
  <div class="runs">${jobs.map(j => `<div class="run-row"><span>${esc(j.started_at)} — ${esc(j.bouquet || 'todos')}</span><span>${esc(j.status)}</span></div>`).join('')}</div>`;
}
boot();
