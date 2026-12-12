const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = cents => (cents/100).toLocaleString('pt-BR',{style:'currency',currency:'BRL'});
const fmtDate = iso => iso ? new Date(iso).toLocaleDateString('pt-BR') : '—';
const STATUS = {active:'Ativo',expiring:'Perto de vencer',expired:'Vencido',blocked:'Bloqueado',pending:'Aguardando pagamento',paid:'Pago',cancelled:'Cancelado',failed:'Falhou'};
let PLANS = [], ME = null, PAY = null, payTimer = null, payPoll = null;
let CONFIRM_TOKEN = '', RESET_TOKEN = '';

async function api(path, opts={}) {
  const r = await fetch(path, {headers:{'Content-Type':'application/json'}, ...opts});
  const data = await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(data.detail || 'Algo deu errado. Tente de novo.');
  return data;
}
function showView(name) {
  for (const v of ['home','register','login','forgot','confirm','reset','account','payment'])
    $('#view-'+v).classList.toggle('hidden', v !== name);
  if (name !== 'payment') stopPayTimers();
  window.scrollTo(0,0);
}
function planCard(p, action) {
  return `<div class="card"><h3>${esc(p.name)}</h3>
    <div class="price">${money(p.price_cents)}<small> / ${p.period_days} dias</small></div>
    <p class="muted">Painel exclusivo no seu subdomínio, sincronia completa e ferramentas.</p>
    <button class="btn" onclick="${action}(${p.id})">Comprar agora</button></div>`;
}
async function loadPlans() {
  const {plans} = await api('/api/site/plans');
  PLANS = plans;
  $('#plans-grid').innerHTML = plans.length
    ? plans.map(p => planCard(p, 'buyPlan')).join('')
    : '<p class="muted">Nenhum plano à venda no momento.</p>';
  $('#buy-plans').innerHTML = plans.map(p => planCard(p, 'buyPlan')).join('');
}
async function buyPlan(planId) {
  if (!ME) { showView('register'); return; }
  try {
    const r = await api('/api/account/purchases', {method:'POST', body:JSON.stringify({plan_id:planId})});
    if (r.payment && r.payment.pix_qr_code) { openPayment(r.payment); return; }
    $('#account-msg').textContent = r.message;
    await loadAccount(); showView('account');
  } catch (e) { alert(e.message); }
}
async function renewPanel(panelId) {
  const sel = document.querySelector(`#renew-plan-${panelId}`);
  try {
    const r = await api(`/api/account/panels/${panelId}/renew`, {method:'POST', body:JSON.stringify({plan_id:Number(sel.value)})});
    if (r.payment && r.payment.pix_qr_code) { openPayment(r.payment); return; }
    $('#account-msg').textContent = r.message;
    await loadAccount();
  } catch (e) { alert(e.message); }
}
async function openPaymentById(paymentId) {
  try {
    const r = await api(`/api/account/payments/${paymentId}`);
    openPayment(r.payment);
  } catch (e) { alert(e.message); }
}
function stopPayTimers() {
  if (payTimer) clearInterval(payTimer);
  if (payPoll) clearInterval(payPoll);
  payTimer = payPoll = null;
}
function openPayment(payment) {
  PAY = payment;
  showView('payment');
  renderPayment();
  stopPayTimers();
  payTimer = setInterval(renderCountdown, 1000);
  // Atualização automática: confere no Mercado Pago a cada 5 segundos.
  payPoll = setInterval(() => checkPayment(true), 5000);
}
function renderPayment() {
  const p = PAY; if (!p) return;
  $('#pay-title').textContent = p.kind === 'renewal' ? 'Renovação por Pix' : 'Pagamento Pix';
  $('#pay-summary').innerHTML =
    `Plano <b>${esc(p.plan_name)}</b> · ${p.period_days} dias · <b>${money(p.amount_cents)}</b>` +
    (p.panel_code ? `<br>Painel ${esc(p.panel_code)}` : '');
  $('#pay-qr').innerHTML = p.pix_qr_base64
    ? `<img alt="QR Code Pix" width="240" height="240" src="data:image/png;base64,${esc(p.pix_qr_base64)}">` : '';
  $('#pay-code').value = p.pix_qr_code || '';
  $('#pay-error').textContent = '';
  const paid = p.status === 'paid';
  const expired = p.status === 'expired' || p.pix_expired;
  $('#pay-check').classList.toggle('hidden', paid || expired);
  $('#pay-regen').classList.toggle('hidden', paid || !expired);
  $('#pay-success').classList.toggle('hidden', !paid);
  if (paid) {
    stopPayTimers();
    $('#pay-status').textContent = 'Pagamento confirmado. Painel liberado!';
    $('#pay-countdown').textContent = '';
    $('#pay-panel-info').innerHTML = p.panel_url
      ? `Seu painel: <a href="${esc(p.panel_url)}" target="_blank" rel="noopener">${esc(p.panel_url)}</a>`
      : 'Seu painel já está na sua área do cliente.';
  } else if (expired) {
    $('#pay-status').textContent = 'Esta cobrança Pix venceu. Gere um novo Pix para o mesmo pedido.';
  } else {
    $('#pay-status').textContent = 'Aguardando pagamento… a liberação é automática após a confirmação.';
  }
  renderCountdown();
}
function renderCountdown() {
  if (!PAY || PAY.status === 'paid' || !PAY.pix_expires_at) return;
  const ms = new Date(PAY.pix_expires_at + 'Z') - Date.now();
  if (ms <= 0) {
    PAY.pix_expired = true;
    $('#pay-countdown').textContent = 'Cobrança vencida.';
    $('#pay-check').classList.add('hidden');
    $('#pay-regen').classList.remove('hidden');
    return;
  }
  const min = Math.floor(ms / 60000), sec = Math.floor(ms % 60000 / 1000);
  $('#pay-countdown').textContent =
    `Válido por mais ${min}:${String(sec).padStart(2,'0')} (vence às ${new Date(PAY.pix_expires_at + 'Z').toLocaleTimeString('pt-BR')}).`;
}
async function checkPayment(silent) {
  if (!PAY || PAY.status === 'paid') return;
  try {
    const r = await api(`/api/account/payments/${PAY.id}/check`, {method:'POST'});
    PAY = r.payment || PAY;
    if (r.panel && PAY) { PAY.panel_code = r.panel.code; PAY.panel_url = r.panel.url; }
    renderPayment();
    if (PAY.status === 'paid') await loadAccount();
    else if (!silent) $('#pay-status').textContent = 'Ainda não consta o pagamento. Se acabou de pagar, aguarde alguns segundos e verifique de novo.';
  } catch (e) { if (!silent) $('#pay-error').textContent = e.message; }
}
$('#pay-check').addEventListener('click', () => checkPayment(false));
$('#pay-regen').addEventListener('click', async () => {
  try {
    const r = await api(`/api/account/payments/${PAY.id}/regenerate-pix`, {method:'POST'});
    openPayment(r.payment);
  } catch (e) { $('#pay-error').textContent = e.message; }
});
$('#pay-copy').addEventListener('click', async () => {
  const code = $('#pay-code').value;
  try { await navigator.clipboard.writeText(code); }
  catch (e) { $('#pay-code').select(); document.execCommand('copy'); }
  $('#pay-status').textContent = 'Código Pix copiado. Cole no aplicativo do seu banco.';
});
$('#pay-back').addEventListener('click', async () => {
  stopPayTimers();
  try { await loadAccount(); } catch (e) {}
  showView('account');
});
$('#pay-panel-pass-btn').addEventListener('click', async () => {
  if (!PAY || !PAY.panel_id) return;
  try {
    await api(`/api/account/panels/${PAY.panel_id}/reset-password`,
      {method:'POST', body:JSON.stringify({password:$('#pay-panel-pass').value})});
    $('#pay-status').textContent = 'Senha do painel salva. Usuário: admin.';
  } catch (e) { $('#pay-error').textContent = e.message; }
});
async function resetPanelPassword(panelId) {
  const password = prompt('Nova senha do login do painel (mínimo 8 caracteres):');
  if (!password) return;
  try {
    await api(`/api/account/panels/${panelId}/reset-password`, {method:'POST', body:JSON.stringify({password})});
    $('#account-msg').textContent = 'Senha do painel redefinida. Usuário: admin.';
  } catch (e) { alert(e.message); }
}
function renderAccount() {
  $('#account-title').textContent = 'Olá, ' + ME.account.name.split(' ')[0];
  $('#confirm-banner').classList.toggle('hidden', !!ME.account.email_confirmed);
  $('#prof-name').value = ME.account.name;
  $('#prof-whats').value = ME.account.whatsapp;
  $('#my-panels').innerHTML = ME.panels.length ? ME.panels.map(p => `
    <div class="card">
      <div class="row" style="justify-content:space-between"><b>${esc(p.code)}</b>
      <span class="badge ${p.status}">${STATUS[p.status] || p.status}</span></div>
      <p class="muted">${esc(p.plan_name || 'Avulso')} · vence em ${fmtDate(p.expires_at)}<br>
      <a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.url)}</a></p>
      <div class="row">
        <a class="btn small" style="text-decoration:none" href="${esc(p.url)}" target="_blank" rel="noopener">Abrir painel</a>
        <button class="btn secondary small" onclick="resetPanelPassword(${p.id})">Redefinir senha</button>
      </div>
      <label style="display:block;margin-top:14px">Renovar com o plano</label>
      <div class="row"><select id="renew-plan-${p.id}" style="flex:1;margin:0">
        ${PLANS.map(pl=>`<option value="${pl.id}">${esc(pl.name)} — ${money(pl.price_cents)} / ${pl.period_days} dias</option>`).join('')}
      </select><button class="btn small" onclick="renewPanel(${p.id})">Renovar</button></div>
    </div>`).join('')
    : '<p class="muted">Você ainda não tem painéis. Compre o primeiro abaixo.</p>';
  $('#my-payments').innerHTML = ME.payments.map(p => `<tr>
    <td>${fmtDate(p.created_at)}</td><td>${p.kind==='purchase'?'Compra':'Renovação'}</td>
    <td>${esc(p.plan_name)}</td><td>${p.panel_code?esc(p.panel_code):'—'}</td>
    <td>${money(p.amount_cents)}</td>
    <td><span class="badge ${p.status}">${STATUS[p.status]||p.status}</span>
    ${(p.status==='pending'||p.status==='expired') && p.pix_qr_code
      ? `<button class="btn small" onclick="openPaymentById(${p.id})">Pagar Pix</button>` : ''}</td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Nenhum pagamento ainda.</td></tr>';
}
async function loadAccount() {
  ME = await api('/api/account/me');
  renderAccount();
  $('#nav-auth').innerHTML = '<button class="btn small" onclick="showView(\'account\')">Minha área</button>';
}
$('#register-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#register-error').textContent = '';
  const payload = {name:$('#reg-name').value, email:$('#reg-email').value,
    cpf:$('#reg-cpf').value, whatsapp:$('#reg-whats').value, password:$('#reg-pass').value};
  try {
    const r = await api('/api/account/register', {method:'POST', body:JSON.stringify(payload)});
    await api('/api/account/login', {method:'POST', body:JSON.stringify({email:payload.email, password:payload.password})});
    await loadAccount(); showView('account');
    $('#account-msg').textContent = r.message || 'Conta criada.';
  } catch (err) { $('#register-error').textContent = err.message; }
});
$('#login-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#login-error').textContent = '';
  try {
    await api('/api/account/login', {method:'POST', body:JSON.stringify({email:$('#login-email').value, password:$('#login-pass').value})});
    await loadAccount(); showView('account');
  } catch (err) { $('#login-error').textContent = err.message; }
});
$('#forgot-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#forgot-error').textContent = ''; $('#forgot-msg').textContent = '';
  try {
    const r = await api('/api/account/forgot-password', {method:'POST',
      body:JSON.stringify({email:$('#forgot-email').value})});
    $('#forgot-msg').textContent = r.message;
  } catch (err) { $('#forgot-error').textContent = err.message; }
});
$('#confirm-btn').addEventListener('click', async () => {
  $('#confirm-error').textContent = ''; $('#confirm-msg').textContent = '';
  try {
    const r = await api('/api/account/confirm-email', {method:'POST',
      body:JSON.stringify({token:CONFIRM_TOKEN})});
    $('#confirm-msg').textContent = r.message;
    $('#confirm-btn').disabled = true;
    try { await loadAccount(); } catch (e) { /* visitante */ }
  } catch (err) { $('#confirm-error').textContent = err.message; }
});
$('#reset-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#reset-error').textContent = ''; $('#reset-msg').textContent = '';
  if ($('#reset-pass').value !== $('#reset-pass2').value) {
    $('#reset-error').textContent = 'As senhas não conferem.'; return;
  }
  try {
    const r = await api('/api/account/reset-password', {method:'POST',
      body:JSON.stringify({token:RESET_TOKEN, password:$('#reset-pass').value})});
    $('#reset-msg').textContent = r.message;
    setTimeout(() => showView('login'), 1200);
  } catch (err) { $('#reset-error').textContent = err.message; }
});
$('#resend-confirm-btn').addEventListener('click', async () => {
  try {
    const r = await api('/api/account/resend-confirmation', {method:'POST'});
    $('#account-msg').textContent = r.message;
    if (r.already_confirmed) await loadAccount();
  } catch (err) { alert(err.message); }
});
$('#logout-btn').addEventListener('click', async () => {
  await api('/api/account/logout', {method:'POST'}); ME = null; location.reload();
});
$('#profile-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#profile-error').textContent = '';
  try {
    await api('/api/account/me', {method:'PUT', body:JSON.stringify({name:$('#prof-name').value, whatsapp:$('#prof-whats').value})});
    $('#account-msg').textContent = 'Dados salvos.';
  } catch (err) { $('#profile-error').textContent = err.message; }
});
(async () => {
  $('#nav-auth').innerHTML = '<button class="btn secondary small" onclick="showView(\'login\')">Entrar</button> <button class="btn small" onclick="showView(\'register\')">Criar conta</button>';
  // Links dos e-mails: ?confirm_token=... / ?reset_token=...
  // O token sai da barra de endereço assim que é lido.
  const params = new URLSearchParams(location.search);
  CONFIRM_TOKEN = params.get('confirm_token') || '';
  RESET_TOKEN = params.get('reset_token') || '';
  if (CONFIRM_TOKEN || RESET_TOKEN)
    history.replaceState(null, '', location.pathname);
  await loadPlans();
  try { await loadAccount(); } catch (e) { /* visitante */ }
  if (CONFIRM_TOKEN) showView('confirm');
  else if (RESET_TOKEN) showView('reset');
})();
