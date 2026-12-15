const $ = s => document.querySelector(s);
const esc = s => String(s ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const money = cents => (cents/100).toLocaleString('pt-BR',{style:'currency',currency:'BRL'});
const fmtDate = iso => iso ? new Date(iso).toLocaleDateString('pt-BR') : '—';
const STATUS = {active:'Ativo',expiring:'Perto de vencer',expired:'Vencido',blocked:'Bloqueado',pending:'Aguardando',paid:'Pago',cancelled:'Cancelado',queued:'Na fila',sending:'Enviando',sent:'Enviada',failed:'Falhou',skipped:'Não enviada'};
let PLANS = [];
let PANELS = [];
let ACCOUNTS = [];

async function api(path, opts={}) {
  const r = await fetch(path, {headers:{'Content-Type':'application/json'}, ...opts});
  const data = await r.json().catch(()=>({}));
  if (!r.ok) throw new Error(data.detail || 'Algo deu errado.');
  return data;
}
function msg(t) { $('#admin-msg').textContent = t; }
let machineTimer = null;
function showSection(name) {
  if (name !== 'dashboard' && machineTimer) {
    clearInterval(machineTimer); machineTimer = null;
  }
  document.querySelectorAll('aside .nav-item').forEach(b => b.classList.toggle('active', b.dataset.view === name));
  for (const v of ['dashboard','accounts','panels','payments','referrals','suggestions','releasenotes','plans','integrations','telegrambot','profile','messages'])
    $('#sec-'+v).classList.toggle('hidden', v !== name);
  ({dashboard:loadDashboard, accounts:loadAccounts, panels:loadPanels,
    payments:loadPayments, referrals:loadReferrals, suggestions:loadSuggestions, releasenotes:loadReleaseNotes, plans:loadPlans, integrations:loadSettings, telegrambot:loadTelegramBot,
    profile:loadProfile,
    messages:loadMessages}[name] || (()=>{}))().catch(e => msg(e.message));
}
document.querySelectorAll('aside .nav-item').forEach(b =>
  b.addEventListener('click', () => showSection(b.dataset.view)));

const fmtBytes = n => {
  if (n == null) return '—';
  const units = ['B','KB','MB','GB','TB'];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) { n /= 1024; i++; }
  return n.toLocaleString('pt-BR',{maximumFractionDigits:i ? 1 : 0}) + ' ' + units[i];
};
const fmtRate = n => n == null ? 'medindo…' : fmtBytes(n) + '/s';
const fmtPct = n => n == null ? 'medindo…' :
  n.toLocaleString('pt-BR',{maximumFractionDigits:1}) + '%';
const barClass = pct => pct >= 90 ? 'crit' : pct >= 70 ? 'warn' : '';
function machineCard(title, value, detail, pct) {
  const bar = pct == null ? '' :
    `<div class="machine-bar ${barClass(pct)}"><i style="width:${Math.min(100, Math.max(0, pct))}%"></i></div>`;
  return `<div class="stat"><b>${esc(value)}</b><span>${esc(title)}</span>${bar}
    <span>${esc(detail)}</span></div>`;
}
async function loadMachine() {
  const m = await api('/api/admin/machine-metrics');
  $('#machine-host').textContent = m.hostname ? '· ' + m.hostname : '';
  const load = (m.load_average || []).join(' · ');
  $('#machine-stats').innerHTML =
    machineCard('CPU · ' + m.cpu_cores + ' núcleos', fmtPct(m.cpu_percent),
      load ? 'Carga média: ' + load : '', m.cpu_percent) +
    machineCard('Memória', fmtPct(m.memory.percent),
      fmtBytes(m.memory.used_bytes) + ' de ' + fmtBytes(m.memory.total_bytes) +
      (m.memory.swap_total_bytes
        ? ' · swap ' + fmtBytes(m.memory.swap_used_bytes) + ' de ' +
          fmtBytes(m.memory.swap_total_bytes) : ''),
      m.memory.percent) +
    machineCard('Disco do sistema', fmtPct(m.disk.percent),
      fmtBytes(m.disk.used_bytes) + ' de ' + fmtBytes(m.disk.total_bytes) +
      ' · ' + fmtBytes(m.disk.free_bytes) + ' livres', m.disk.percent) +
    `<div class="stat"><b>${esc(fmtRate(m.network.rx_bytes_per_second))}</b>
      <span>Rede · entrada ↓</span>
      <div class="machine-net">Saída ↑ <b>${esc(fmtRate(m.network.tx_bytes_per_second))}</b><br>
      <span class="muted">Total ↓ ${esc(fmtBytes(m.network.rx_bytes))} · ↑ ${esc(fmtBytes(m.network.tx_bytes))}</span></div></div>`;
  const days = Math.floor(m.uptime_seconds / 86400);
  const hours = Math.floor(m.uptime_seconds % 86400 / 3600);
  const minutes = Math.floor(m.uptime_seconds % 3600 / 60);
  $('#machine-extra').textContent = 'Tempo ligado: ' +
    (days ? days + 'd ' : '') + hours + 'h ' + minutes + 'min · atualiza sozinho a cada 3 segundos';
}
async function loadDashboard() {
  loadMachine().catch(() => {});
  if (!machineTimer)
    machineTimer = setInterval(() => {
      if (!$('#sec-dashboard').classList.contains('hidden'))
        loadMachine().catch(() => {});
    }, 3000);
  const d = await api('/api/admin/dashboard');
  const cards = [['Clientes',d.accounts],['Painéis',d.panels],['Painéis ativos',d.panels_active],
    ['Perto de vencer',d.panels_expiring],['Vencidos',d.panels_expired],
    ['Pagamentos aguardando',d.payments_pending],['Vendas pagas',d.sales],
    ['Receita',money(d.revenue_cents)]];
  $('#dash-stats').innerHTML = cards.map(([k,v]) =>
    `<div class="stat"><b>${esc(v)}</b><span>${k}</span></div>`).join('');
  $('#dash-upcoming').innerHTML = d.upcoming.map(p => `<tr>
    <td><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.code)}</a></td>
    <td>${esc(p.account_name || 'Sem cliente')}</td><td>${esc(p.plan_name || 'Avulso')}</td>
    <td>${fmtDate(p.expires_at)}</td>
    <td><span class="badge ${p.status}">${STATUS[p.status]||p.status}</span><br><span class="muted">Redefinições: ${p.reset_count ?? 0}/${p.reset_limit ?? 5}</span></td></tr>`).join('')
    || '<tr><td colspan="5" class="muted">Nenhum painel ainda.</td></tr>';
}
let ACCOUNT_ROWS = [];
async function loadAccounts() {
  const q = encodeURIComponent($('#accounts-q').value || '');
  const {accounts} = await api('/api/admin/accounts?q=' + q);
  ACCOUNT_ROWS = accounts;
  $('#accounts-body').innerHTML = accounts.map(a => `<tr><td>${esc(a.name)}</td>
    <td>${esc(a.email)}</td><td>${esc(a.whatsapp)}</td><td>${a.panels}</td>
    <td>${fmtDate(a.created_at)}</td>
    <td><div class="row">
      <button class="btn secondary small" onclick="editAccount(${a.id})">Editar</button>
      <button class="btn danger small" onclick="deleteAccount(${a.id})">Excluir</button>
    </div></td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Nenhum cliente.</td></tr>';
}
$('#accounts-q').addEventListener('input', () => loadAccounts().catch(()=>{}));
function editAccount(id) {
  const a = ACCOUNT_ROWS.find(row => row.id === id);
  if (!a) return;
  $('#account-edit-id').value = a.id;
  $('#account-edit-name').value = a.name || '';
  $('#account-edit-email').value = a.email || '';
  $('#account-edit-cpf').value = a.cpf || '';
  $('#account-edit-whatsapp').value = a.whatsapp || '';
  $('#account-edit-error').textContent = '';
  $('#account-edit-modal').classList.remove('hidden');
  $('#account-edit-name').focus();
}
function closeAccountEdit() {
  $('#account-edit-modal').classList.add('hidden');
}
$('#account-edit-cancel').addEventListener('click', closeAccountEdit);
$('#account-edit-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeAccountEdit();
});
$('#account-edit-form').addEventListener('submit', async e => {
  e.preventDefault();
  const id = $('#account-edit-id').value;
  try {
    await api('/api/admin/accounts/' + id, {method:'PUT', body:JSON.stringify({
      name: $('#account-edit-name').value,
      email: $('#account-edit-email').value,
      cpf: $('#account-edit-cpf').value,
      whatsapp: $('#account-edit-whatsapp').value})});
    closeAccountEdit();
    msg('Cliente atualizado.');
    await loadAccounts();
  } catch (err) {
    $('#account-edit-error').textContent = err.message;
  }
});
let accountDeleteId = null;
function deleteAccount(id) {
  const a = ACCOUNT_ROWS.find(row => row.id === id);
  if (!a) return;
  accountDeleteId = id;
  const panelsText = a.panels
    ? `Ele tem <b>${a.panels} painel(is) vinculado(s)</b>: os painéis <b>não serão apagados</b> — serão desvinculados e continuarão no sistema como avulsos, com o mesmo endereço, configurações e vencimento.`
    : 'Ele não tem painel vinculado.';
  $('#account-delete-text').innerHTML =
    `Excluir o cliente <b>${esc(a.name)}</b> (${esc(a.email)})? ` +
    `A conta e o acesso dele serão removidos. ${panelsText} ` +
    'Os pagamentos ficam guardados como histórico. Essa ação não tem volta.';
  $('#account-delete-error').textContent = '';
  $('#account-delete-modal').classList.remove('hidden');
}
function closeAccountDelete() {
  $('#account-delete-modal').classList.add('hidden');
  accountDeleteId = null;
}
$('#account-delete-cancel').addEventListener('click', closeAccountDelete);
$('#account-delete-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) closeAccountDelete();
});
$('#account-delete-confirm').addEventListener('click', async () => {
  if (!accountDeleteId) return;
  try {
    const r = await api('/api/admin/accounts/' + accountDeleteId,
      {method:'DELETE', body:JSON.stringify({confirm:true})});
    closeAccountDelete();
    msg(r.panels_unlinked
      ? `Cliente excluído. ${r.panels_unlinked} painel(is) desvinculado(s) e mantido(s) no sistema.`
      : 'Cliente excluído.');
    await loadAccounts();
  } catch (err) {
    $('#account-delete-error').textContent = err.message;
  }
});
async function loadPanels() {
  const [{panels}, {accounts}, {plans}] = await Promise.all([
    api('/api/admin/panels'), api('/api/admin/accounts'),
    api('/api/admin/plans')]);
  PANELS = panels; ACCOUNTS = accounts; PLANS = plans;
  $('#panels-body').innerHTML = panels.map(p => `<tr>
    <td><a href="${esc(p.url)}" target="_blank" rel="noopener">${esc(p.code)}</a></td>
    <td>${esc(p.account_name || 'Sem cliente')}<br><span class="muted">${esc(p.account_email)}</span></td>
    <td>${esc(p.plan_name || 'Avulso')}</td><td>${fmtDate(p.expires_at)}</td>
    <td><span class="badge ${p.status}">${STATUS[p.status]||p.status}</span><br><span class="muted">Redefinições: ${p.reset_count ?? 0}/${p.reset_limit ?? 5}</span></td>
    <td><div class="row">
      <button class="btn secondary small" onclick="editPanel(${p.id})">Editar</button>
      <button class="btn secondary small" onclick="panelAction(${p.id},'extend')">+ dias</button>
      <button class="btn secondary small" onclick="panelAction(${p.id},'reset-allow')">+1 redefinição</button>
      ${p.status==='blocked'
        ? `<button class="btn small" onclick="panelAction(${p.id},'unblock')">Desbloquear</button>`
        : `<button class="btn danger small" onclick="panelAction(${p.id},'block')">Bloquear</button>`}
    </div></td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Nenhum painel.</td></tr>';
}
function dateInputValue(days = 0) {
  const d = new Date();
  d.setDate(d.getDate() + days);
  const pad = n => String(n).padStart(2, '0');
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`;
}
let createdPanelText = '';
async function openPanelCreate() {
  if (!ACCOUNTS.length) {
    try { await loadPanels(); } catch (e) { msg(e.message); }
  }
  $('#panel-create-account').innerHTML =
    '<option value="">Sem cliente</option>' + ACCOUNTS.map(a =>
      `<option value="${a.id}">${esc(a.name)} — ${esc(a.email)}</option>`).join('');
  $('#panel-create-code').value = '';
  $('#panel-create-whatsapp').value = '';
  $('#panel-create-whatsapp-status').textContent = '';
  $('#panel-create-whatsapp-status').classList.add('hidden');
  $('#panel-create-expires').min = dateInputValue(0);
  $('#panel-create-expires').value = dateInputValue(30);
  $('#panel-create-error').textContent = '';
  $('#panel-create-copied').textContent = '';
  $('#panel-create-password').textContent = '';
  createdPanelText = '';
  $('#panel-create-form').classList.remove('hidden');
  $('#panel-create-success').classList.add('hidden');
  $('#panel-create-modal').classList.remove('hidden');
  $('#panel-create-account').focus();
}
function closePanelCreate() {
  $('#panel-create-modal').classList.add('hidden');
  $('#panel-create-password').textContent = '';
  $('#panel-create-copied').textContent = '';
  createdPanelText = '';
}
$('#panel-create-open').addEventListener('click', openPanelCreate);
$('#panel-create-cancel').addEventListener('click', closePanelCreate);
$('#panel-create-close').addEventListener('click', closePanelCreate);
$('#panel-create-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) closePanelCreate();
});
$('#panel-create-code').addEventListener('input', e => {
  e.target.value = e.target.value.toLowerCase();
});
$('#panel-create-whatsapp').addEventListener('input', e => {
  let digits = e.target.value.replace(/\D/g, '');
  if (digits.length > 11 && digits.startsWith('55'))
    digits = digits.slice(2);
  digits = digits.slice(0, 11);
  if (digits.length > 6) {
    const cut = digits.length > 10 ? 7 : 6;
    e.target.value =
      `(${digits.slice(0, 2)}) ${digits.slice(2, cut)}-${digits.slice(cut)}`;
  } else if (digits.length > 2) {
    e.target.value = `(${digits.slice(0, 2)}) ${digits.slice(2)}`;
  } else {
    e.target.value = digits;
  }
});
document.querySelectorAll('.panel-create-days').forEach(btn =>
  btn.addEventListener('click', () => {
    $('#panel-create-expires').value =
      dateInputValue(Number(btn.dataset.days));
  }));
$('#panel-create-copy').addEventListener('click', async () => {
  if (!createdPanelText) return;
  try {
    await navigator.clipboard.writeText(createdPanelText);
  } catch (e) {
    const area = document.createElement('textarea');
    area.value = createdPanelText;
    document.body.appendChild(area);
    area.select();
    document.execCommand('copy');
    area.remove();
  }
  $('#panel-create-copied').textContent = 'Dados copiados.';
});
$('#panel-create-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#panel-create-error').textContent = '';
  const accountId = $('#panel-create-account').value;
  const payload = {
    account_id: accountId ? Number(accountId) : null,
    code: $('#panel-create-code').value.trim().toLowerCase(),
    whatsapp: $('#panel-create-whatsapp').value.trim(),
    expires_at: $('#panel-create-expires').value};
  const saveBtn = $('#panel-create-save');
  saveBtn.disabled = true;
  try {
    const r = await api('/api/admin/panels',
      {method:'POST', body:JSON.stringify(payload)});
    const url = $('#panel-create-url');
    url.href = r.panel.url;
    url.textContent = r.panel.url;
    $('#panel-create-username').textContent = r.panel_username;
    $('#panel-create-password').textContent = r.panel_temp_password;
    $('#panel-create-expiry').textContent = fmtDate(r.panel.expires_at);
    const whatsappStatus = $('#panel-create-whatsapp-status');
    whatsappStatus.textContent = r.whatsapp?.message || '';
    whatsappStatus.classList.toggle('hidden', !r.whatsapp?.message);
    createdPanelText =
      `Painel AlpSync: ${r.panel.url}\n` +
      `Usuário: ${r.panel_username}\n` +
      `Senha temporária: ${r.panel_temp_password}\n` +
      `Vencimento: ${fmtDate(r.panel.expires_at)}`;
    $('#panel-create-form').classList.add('hidden');
    $('#panel-create-success').classList.remove('hidden');
    msg('Painel avulso criado.');
    await loadPanels();
  } catch (err) {
    $('#panel-create-error').textContent = err.message;
  } finally { saveBtn.disabled = false; }
});
let editingPanelCode = '';
function updatePanelCodeWarning() {
  const code = $('#panel-edit-code').value.trim().toLowerCase();
  const warning = $('#panel-edit-code-warning');
  if (code && code !== editingPanelCode) {
    warning.textContent =
      `Atenção: ao salvar, o endereço antigo (${editingPanelCode}.alpsync.xyz) ` +
      `deixa de funcionar e o novo (${code}.alpsync.xyz) passa a valer.`;
    warning.classList.remove('hidden');
  } else {
    warning.textContent = '';
    warning.classList.add('hidden');
  }
}
function editPanel(id) {
  const p = PANELS.find(x => x.id === id); if (!p) return;
  editingPanelCode = p.code;
  $('#panel-edit-id').value = p.id;
  $('#panel-edit-code').value = p.code;
  $('#panel-edit-account').innerHTML =
    '<option value="">Sem cliente</option>' + ACCOUNTS.map(a =>
      `<option value="${a.id}">${esc(a.name)} — ${esc(a.email)}</option>`).join('');
  $('#panel-edit-account').value = p.account_id ?? '';
  $('#panel-edit-plan').innerHTML =
    '<option value="">Sem plano</option>' + PLANS.map(plan =>
      `<option value="${plan.id}">${esc(plan.name)} — ${plan.period_days} dias · ${money(plan.price_cents)}${plan.active ? '' : ' (inativo)'}</option>`).join('');
  $('#panel-edit-plan').value = p.plan_id ?? '';
  $('#panel-edit-error').textContent = '';
  updatePanelCodeWarning();
  $('#panel-edit-modal').classList.remove('hidden');
  $('#panel-edit-code').focus();
}
function closePanelEdit() {
  $('#panel-edit-modal').classList.add('hidden');
}
$('#panel-edit-code').addEventListener('input', e => {
  e.target.value = e.target.value.toLowerCase();
  updatePanelCodeWarning();
});
$('#panel-edit-cancel').addEventListener('click', closePanelEdit);
$('#panel-edit-modal').addEventListener('click', e => {
  if (e.target === e.currentTarget) closePanelEdit();
});
$('#panel-edit-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#panel-edit-error').textContent = '';
  const id = $('#panel-edit-id').value;
  const accountId = $('#panel-edit-account').value;
  const planId = $('#panel-edit-plan').value;
  const payload = {
    code:$('#panel-edit-code').value.trim().toLowerCase(),
    account_id:accountId ? Number(accountId) : null,
    plan_id:planId ? Number(planId) : null};
  const saveBtn = $('#panel-edit-save');
  saveBtn.disabled = true;
  try {
    await api(`/api/admin/panels/${id}`,
      {method:'PUT', body:JSON.stringify(payload)});
    closePanelEdit();
    msg('Painel atualizado.');
    await loadPanels();
  } catch (err) {
    $('#panel-edit-error').textContent = err.message;
  } finally { saveBtn.disabled = false; }
});
async function panelAction(id, action) {
  let body = {};
  if (action === 'extend') {
    const days = prompt('Estender o vencimento em quantos dias?');
    if (!days) return;
    body = {days:Number(days)};
  }
  if (action === 'block' && !confirm('Bloquear este painel? O cliente perde o acesso até desbloquear.')) return;
  if (action === 'reset-allow' && !confirm('Liberar mais uma redefinição (Redefinir tudo) para este painel?')) return;
  try {
    await api(`/api/admin/panels/${id}/${action}`, {method:'POST', body:JSON.stringify(body)});
    msg('Painel atualizado.'); await loadPanels();
  } catch (e) { alert(e.message); }
}
async function loadPayments() {
  const {payments} = await api('/api/admin/payments');
  $('#payments-body').innerHTML = payments.map(p => `<tr>
    <td>${fmtDate(p.created_at)}</td><td>${esc(p.account_name)}</td>
    <td>${p.kind==='purchase'?'Compra':'Renovação'}</td><td>${esc(p.plan_name)}</td>
    <td>${p.panel_code?esc(p.panel_code):'—'}</td><td>${money(p.amount_cents)}${p.discount_cents ? `<br><span class="muted">desconto indicação −${money(p.discount_cents)}</span>` : ''}</td>
    <td><span class="badge ${p.status}">${STATUS[p.status]||p.status}</span><br><span class="muted">Redefinições: ${p.reset_count ?? 0}/${p.reset_limit ?? 5}</span></td>
    <td>${p.status==='pending' ? `<div class="row">
      <button class="btn small" onclick="confirmPayment(${p.id})">Confirmar</button>
      <button class="btn secondary small" onclick="cancelPayment(${p.id})">Cancelar</button></div>` : ''}</td></tr>`).join('')
    || '<tr><td colspan="8" class="muted">Nenhum pagamento.</td></tr>';
}
async function confirmPayment(id) {
  if (!confirm('Confirmar o pagamento e liberar/renovar o painel?')) return;
  try {
    const r = await api(`/api/admin/payments/${id}/confirm`, {method:'POST'});
    let text = 'Pagamento confirmado. Painel: ' + (r.panel ? r.panel.url : '');
    if (r.panel_temp_password)
      text += `\nLogin do painel — usuário: ${r.panel_username} · senha temporária: ${r.panel_temp_password}\n(Anote agora: ela não é mostrada de novo. O cliente pode redefinir na área dele.)`;
    alert(text); msg('Pagamento confirmado.');
    await loadPayments();
  } catch (e) { alert(e.message); }
}
async function cancelPayment(id) {
  if (!confirm('Cancelar este pagamento pendente?')) return;
  try { await api(`/api/admin/payments/${id}/cancel`, {method:'POST'}); await loadPayments(); }
  catch (e) { alert(e.message); }
}
const REF_STATUS = {available:'Disponível',reserved:'Reservado',used:'Usado'};
async function loadReferrals() {
  const d = await api('/api/admin/referrals');
  $('#referral-percent').value = d.percent;
  const cards = [
    ['Cadastros por indicação', d.registered],
    ['Indicados que compraram', d.purchased],
    ['Vendas de indicação', d.referral_sales_count + ' · ' + money(d.referral_revenue_cents)],
    ['Vendas normais', d.normal_sales_count + ' · ' + money(d.normal_revenue_cents)],
    ['Renovações com desconto', d.discounted_renewals_count + ' · ' + money(d.discounted_renewals_revenue_cents)],
    ['Descontos gerados', d.discounts_generated],
    ['Descontos usados', d.discounts_used + ' · −' + money(d.discount_cents_used)],
    ['Descontos pendentes', d.discounts_pending + ' (' + d.discounts_available + ' disponíveis, ' + d.discounts_reserved + ' reservados)'],
    ['Receita total paga', money(d.total_revenue_cents)],
  ];
  $('#referral-stats').innerHTML = cards.map(([k,v]) =>
    `<div class="stat"><b>${esc(v)}</b><span>${k}</span></div>`).join('');
  $('#referrals-body').innerHTML = d.rows.map(r => `<tr>
    <td>${esc(r.referrer_name)}<br><span class="muted">${esc(r.referrer_email)}</span></td>
    <td>${esc(r.referred_name)}<br><span class="muted">${esc(r.referred_email)}</span></td>
    <td>${fmtDate(r.registered_at)}</td>
    <td>${r.purchased ? 'Sim · ' + fmtDate(r.purchase_paid_at) : 'Ainda não'}</td>
    <td>${r.purchase_amount_cents != null ? money(r.purchase_amount_cents) : '—'}</td>
    <td>${r.discount_percent ? r.discount_percent + '% · ' + (REF_STATUS[r.discount_status] || r.discount_status) : '—'}</td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Nenhuma indicação ainda.</td></tr>';
}
$('#referral-percent-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#referral-percent-error').textContent = '';
  try {
    const r = await api('/api/admin/referrals/settings', {method:'PUT',
      body:JSON.stringify({percent:Number($('#referral-percent').value)})});
    msg(r.message); await loadReferrals();
  } catch (err) { $('#referral-percent-error').textContent = err.message; }
});
async function loadPlans() {
  const {plans} = await api('/api/admin/plans');
  PLANS = plans;
  $('#plans-body').innerHTML = plans.map(p => `<tr><td>${esc(p.name)}</td>
    <td>${money(p.price_cents)}</td><td>${p.period_days} dias</td>
    <td>${p.active?'Sim':'Não'}</td>
    <td><button class="btn secondary small" onclick="editPlan(${p.id})">Editar</button></td></tr>`).join('')
    || '<tr><td colspan="5" class="muted">Nenhum plano criado. Crie o primeiro acima.</td></tr>';
}
function resetPlanForm() {
  $('#plan-form').reset(); $('#plan-id').value = ''; $('#plan-active').checked = true;
  $('#plan-form-title').textContent = 'Novo plano';
}
function editPlan(id) {
  const p = PLANS.find(x => x.id === id); if (!p) return;
  $('#plan-id').value = p.id; $('#plan-name').value = p.name;
  $('#plan-price').value = (p.price_cents/100).toFixed(2).replace('.', ',');
  $('#plan-period').value = p.period_days; $('#plan-order').value = p.sort_order;
  $('#plan-active').checked = p.active;
  $('#plan-form-title').textContent = 'Editar plano';
}
$('#plan-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#plan-error').textContent = '';
  const payload = {name:$('#plan-name').value,
    price:parseFloat($('#plan-price').value.replace(/\./g,'').replace(',','.')),
    period_days:Number($('#plan-period').value),
    sort_order:Number($('#plan-order').value || 0),
    active:$('#plan-active').checked};
  const id = $('#plan-id').value;
  try {
    await api(id ? `/api/admin/plans/${id}` : '/api/admin/plans',
      {method:id ? 'PUT' : 'POST', body:JSON.stringify(payload)});
    msg('Plano salvo e já publicado no site de vendas.');
    resetPlanForm(); await loadPlans();
  } catch (err) { $('#plan-error').textContent = err.message; }
});
const WARNINGS = [['5','5 dias antes'],['3','3 dias antes'],['1','1 dia antes'],['0','No dia'],['-1','Quando vencer']];
const SETTINGS_DIRTY = {
  mercadopago:'mp-dirty', evolution:'evo-dirty',
  whatsapp_messages:'whats-messages-dirty', email:'email-dirty',
  email_templates:'email-templates-dirty', support:'support-dirty',
  premiere_epg:'premiere-epg-dirty', fut_api:'fut-api-dirty'};
async function loadSettings(onlySection = null) {
  const {settings} = await api('/api/admin/settings');
  // Ao salvar um card, só ele é recarregado: alterações ainda não
  // salvas nos outros cards continuam na tela.
  const shouldLoad = section => !onlySection || onlySection === section;
  if (shouldLoad('mercadopago')) {
  $('#set-mp-token').value = '';
  $('#set-mp-public').value = '';
  $('#set-mp-force-pix').checked =
    settings.mercadopago_force_pix_only !== '0';
  $('#set-mp-webhook-secret').value = '';
  $('#set-mp-pix-minutes').value = settings.mercadopago_pix_expiration_minutes || '';
  $('#mp-token-state').textContent = settings.mercadopago_access_token.configured
    ? `Access Token configurado (${settings.mercadopago_access_token.masked || '••••'}).`
    : 'Access Token ainda não configurado.';
  $('#mp-public-state').textContent = settings.mercadopago_public_key.configured
    ? `Public Key configurada (${settings.mercadopago_public_key.masked || '••••'}).`
    : 'Public Key ainda não configurada.';
  $('#mp-webhook-state').textContent = settings.mercadopago_webhook_secret.configured
    ? `Segredo do webhook configurado (${settings.mercadopago_webhook_secret.masked || '••••'}).`
    : 'Segredo do webhook não configurado (opcional). Sem ele, o pagamento é confirmado na API do Mercado Pago antes de liberar.';
  }
  if (shouldLoad('evolution')) {
  $('#set-evo-url').value = settings.evolution_url || '';
  $('#set-evo-instance').value = settings.evolution_instance || '';
  $('#set-evo-key').value = '';
  $('#evo-key-state').textContent = settings.evolution_api_key.configured
    ? `API key configurada (${settings.evolution_api_key.masked || '••••'}).`
    : 'API key ainda não configurada.';
  $('#set-whats-enabled').checked = settings.whatsapp_enabled !== '0';
  $('#set-evo-delay').value = settings.evolution_send_delay_seconds || '';
  $('#set-evo-daily').value = settings.evolution_daily_limit || '';
  }
  if (shouldLoad('email')) {
  $('#set-email-enabled').checked = settings.email_enabled !== '0';
  $('#set-smtp-host').value = settings.smtp_host || '';
  $('#set-smtp-port').value = settings.smtp_port || '';
  $('#set-smtp-security').value = settings.smtp_security || 'starttls';
  $('#set-smtp-user').value = settings.smtp_user || '';
  $('#set-smtp-pass').value = '';
  $('#set-smtp-from-name').value = settings.smtp_from_name || '';
  $('#set-smtp-from').value = settings.smtp_from || '';
  $('#smtp-pass-state').textContent = settings.smtp_password.configured
    ? `Senha SMTP configurada (${settings.smtp_password.masked || '••••'}).`
    : 'Senha SMTP ainda não configurada.';
  }
  if (shouldLoad('email_templates')) {
  $('#email-placeholders').textContent =
    (settings.email_placeholders || []).map(p => '{' + p + '}').join(' ');
  const emailTemplates = settings.email_templates || {};
  const emailLabels = settings.email_template_labels || {};
  $('#email-templates').innerHTML = Object.keys(emailTemplates).map(marco =>
    `<label>${esc(emailLabels[marco] || marco)} — assunto</label>
     <input data-email-subject="${esc(marco)}" maxlength="200" value="${esc(emailTemplates[marco].subject || '')}">
     <label>${esc(emailLabels[marco] || marco)} — corpo</label>
     <textarea data-email-template="${esc(marco)}" rows="5" maxlength="5000">${esc(emailTemplates[marco].body || '')}</textarea>`).join('');
  }
  if (shouldLoad('whatsapp_messages')) {
  $('#whats-placeholders').textContent =
    (settings.whatsapp_placeholders || []).map(p => '{' + p + '}').join(' ');
  const templates = settings.whatsapp_templates || {};
  const labels = settings.whatsapp_template_labels || {};
  $('#whats-templates').innerHTML = Object.keys(templates).map(marco =>
    `<label>${esc(labels[marco] || marco)}</label>
     <textarea data-template="${esc(marco)}" rows="4" maxlength="2000">${esc(templates[marco])}</textarea>`).join('');
  const sched = settings.warning_schedule || {};
  $('#warning-schedule').innerHTML = WARNINGS.map(([k,label]) =>
    `<label class="row" style="gap:6px"><input type="checkbox" data-warn="${k}" ${sched[k] !== false ? 'checked' : ''} style="width:auto;margin:0"> ${label}</label>`).join('');
  }
  if (shouldLoad('support')) {
  $('#set-support-whats').value = settings.support_whatsapp || '';
  $('#set-support-email').value = settings.support_email || '';
  }
  if (shouldLoad('fut_api')) {
  $('#set-fut-token').value = '';
  $('#set-fut-base').value = settings.fut_api_base_url || '';
  $('#fut-token-state').textContent = settings.fut_api_token.configured
    ? `Token configurado (${settings.fut_api_token.masked || '••••'}).`
    : 'Token ainda não configurado — Jogos do dia e Canal de jogos ficam sem fonte até cadastrar.';
  }
  if (shouldLoad('premiere_epg')) {
  $('#set-premiere-epg-enabled').checked =
    settings.premiere_epg_enabled !== '0';
  }
  if (shouldLoad('telegram_bot')) {
  $('#set-telegram-token').value = '';
  const tgBot = settings.telegram_bot || {};
  $('#telegram-bot-state').textContent = tgBot.configured
    ? `Bot @${tgBot.username} conectado — os clientes já podem conectar o Telegram no painel deles. Para trocar, cole o token novo e salve.`
    : 'Bot ainda não configurado — crie o bot no @BotFather, cole o token aqui e salve. Até lá, nada muda para os clientes.';
  }
  for (const [section, id] of Object.entries(SETTINGS_DIRTY)) {
    if (!shouldLoad(section)) continue;
    const el = document.getElementById(id);
    if (el) el.classList.add('hidden');
  }
}
function collectSettings(section) {
  // Cada botão coleta somente os campos do seu próprio card. O
  // backend também valida a seção e recusa chaves de outro card.
  if (section === 'mercadopago') return {
    mercadopago_access_token:$('#set-mp-token').value,
    mercadopago_public_key:$('#set-mp-public').value,
    mercadopago_force_pix_only:$('#set-mp-force-pix').checked ? '1' : '0',
    mercadopago_webhook_secret:$('#set-mp-webhook-secret').value,
    mercadopago_pix_expiration_minutes:$('#set-mp-pix-minutes').value};
  if (section === 'evolution') return {
    evolution_url:$('#set-evo-url').value,
    evolution_instance:$('#set-evo-instance').value,
    evolution_api_key:$('#set-evo-key').value,
    whatsapp_enabled:$('#set-whats-enabled').checked ? '1' : '0',
    evolution_send_delay_seconds:$('#set-evo-delay').value,
    evolution_daily_limit:$('#set-evo-daily').value};
  if (section === 'whatsapp_messages') {
    const warning_schedule = {};
    document.querySelectorAll('[data-warn]')
      .forEach(c => warning_schedule[c.dataset.warn] = c.checked);
    return {
      whatsapp_templates:Object.fromEntries(
        [...document.querySelectorAll('[data-template]')]
          .map(t => [t.dataset.template, t.value])),
      warning_schedule};
  }
  if (section === 'email') return {
    email_enabled:$('#set-email-enabled').checked ? '1' : '0',
    smtp_host:$('#set-smtp-host').value, smtp_port:$('#set-smtp-port').value,
    smtp_security:$('#set-smtp-security').value,
    smtp_user:$('#set-smtp-user').value, smtp_password:$('#set-smtp-pass').value,
    smtp_from_name:$('#set-smtp-from-name').value,
    smtp_from:$('#set-smtp-from').value};
  if (section === 'email_templates') return {
    email_templates:Object.fromEntries(
      [...document.querySelectorAll('[data-email-template]')]
        .map(t => [t.dataset.emailTemplate, {
          subject:(document.querySelector(
            `[data-email-subject="${t.dataset.emailTemplate}"]`) || {}).value || '',
          body:t.value}]))};
  if (section === 'support') return {
    support_whatsapp:$('#set-support-whats').value,
    support_email:$('#set-support-email').value};
  if (section === 'premiere_epg') return {
    premiere_epg_enabled:$('#set-premiere-epg-enabled').checked ? '1' : '0'};
  if (section === 'fut_api') return {
    fut_api_token:$('#set-fut-token').value,
    fut_api_base_url:$('#set-fut-base').value};
  throw new Error('Seção de integrações desconhecida.');
}
const SETTINGS_SECTION_LABELS = {
  mercadopago:'Mercado Pago', evolution:'Evolution API',
  whatsapp_messages:'Mensagens automáticas do WhatsApp',
  email:'E-mail (SMTP)', email_templates:'Modelos dos e-mails',
  support:'Suporte', premiere_epg:'Grade externa de EPG',
  fut_api:'API de jogos (API Fut)'};
async function saveSettings(section, feedbackEl, btn) {
  if (feedbackEl) feedbackEl.textContent = 'Salvando…';
  if (btn) btn.disabled = true;
  try {
    await api('/api/admin/settings', {method:'PUT',
      body:JSON.stringify({section, settings:collectSettings(section)})});
    msg(`${SETTINGS_SECTION_LABELS[section]} salvo.`);
    await loadSettings(section);
    if (feedbackEl) feedbackEl.textContent =
      (section === 'mercadopago' || section === 'evolution' ||
       section === 'email' || section === 'fut_api')
        ? 'Salvo. Agora pode testar a conexão.' : 'Salvo.';
  } catch (err) {
    if (feedbackEl) feedbackEl.textContent = err.message;
    else alert(err.message);
  } finally { if (btn) btn.disabled = false; }
}
$('#settings-form').addEventListener('submit', e => {
  // Sem salvamento geral: cada card tem o seu botão Salvar.
  e.preventDefault();
});
for (const [section, btnId, resultId] of [
  ['mercadopago','mp-save-btn','mp-save-result'],
  ['evolution','evo-save-btn','evo-save-result'],
  ['whatsapp_messages','whats-messages-save-btn',
   'whats-messages-save-result'],
  ['email','email-save-btn','email-save-result'],
  ['email_templates','email-templates-save-btn',
   'email-templates-save-result'],
  ['support','support-save-btn','support-save-result'],
  ['premiere_epg','premiere-epg-save-btn','premiere-epg-save-result'],
  ['fut_api','fut-api-save-btn','fut-api-save-result']]) {
  document.getElementById(btnId).addEventListener('click', e =>
    saveSettings(section, document.getElementById(resultId),
                 e.currentTarget));
}
// Aviso de alteração digitada e ainda não salva, por card: os textos
// de estado e os testes refletem o que está salvo, não o digitado.
for (const [cardId, dirtyId] of [
  ['card-mp','mp-dirty'], ['card-evo','evo-dirty'],
  ['card-whatsapp-messages','whats-messages-dirty'],
  ['card-email','email-dirty'],
  ['card-email-templates','email-templates-dirty'],
  ['card-support','support-dirty'],
  ['card-premiere-epg','premiere-epg-dirty'],
  ['card-fut-api','fut-api-dirty']]) {
  const card = document.getElementById(cardId);
  if (!card) continue;
  const show = e => {
    if (e.target.id === 'evo-test-number' ||
        e.target.id === 'email-test-to') return;
    document.getElementById(dirtyId).classList.remove('hidden');
  };
  card.addEventListener('input', show);
  card.addEventListener('change', show);
}

async function loadTelegramBot() {
  const r = await api('/api/admin/telegram-bot');
  const c = r.counts || {};
  const card = (v, label) => `<div class="stat"><b>${v ?? 0}</b><span>${label}</span></div>`;
  $('#telegram-bot-stats').innerHTML =
    card(c.clients, 'Clientes conectados') +
    card(c.panels, 'Painéis conectados') +
    card(c.channels, 'Canais conectados') +
    card(c.privates, 'Privados conectados') +
    card(c.groups, 'Grupos conectados') +
    card(c.pending, 'Aguardando confirmação');
  const dests = r.destinations || [];
  $('#telegram-bot-empty').textContent = dests.length ? '' :
    'Nenhum cliente conectou o Telegram ainda. Quando conectarem pelo painel, aparecem aqui.';
  $('#telegram-bot-destinations').innerHTML = dests.map(d => `<tr>
    <td>${esc(d.client_name || '—')}${d.client_email ? `<br><span class="muted">${esc(d.client_email)}</span>` : ''}</td>
    <td>${esc(d.panel_code)}</td>
    <td>${esc(d.title || d.chat_id)}${d.username ? ` <span class="muted">@${esc(d.username)}</span>` : ''}</td>
    <td>${esc(d.chat_type_label)}</td>
    <td>${d.status === 'active' ? 'Conectado' : 'Aguardando confirmação'}</td>
    <td>${fmtDate(d.confirmed_at || d.created_at)}</td>
    <td><button class="btn secondary small" type="button" data-tg-disconnect="${d.id}" data-tg-label="${esc(d.title || d.chat_id)}">Desconectar</button></td>
  </tr>`).join('');
  document.querySelectorAll('[data-tg-disconnect]').forEach(btn =>
    btn.addEventListener('click', async () => {
      if (!confirm(`Desconectar "${btn.dataset.tgLabel}" do bot? Esse destino para de receber os avisos daquele painel. Os outros não são afetados.`)) return;
      try {
        const rr = await api('/api/admin/telegram-bot/destinations/' + btn.dataset.tgDisconnect, {method:'DELETE'});
        msg(rr.message);
        await loadTelegramBot();
      } catch (err) { msg(err.message); }
    }));
  // Estado do token, igual ao card de configuração abaixo.
  const tgBot = r.bot || {};
  $('#telegram-bot-state').textContent = tgBot.configured
    ? `Bot @${tgBot.username} conectado — os clientes já podem conectar o Telegram no painel deles. Para trocar, cole o token novo e salve.`
    : 'Bot ainda não configurado — crie o bot no @BotFather, cole o token aqui e salve. Até lá, nada muda para os clientes.';
}

$('#telegram-bot-save-btn').addEventListener('click', async (e) => {
  const btn = e.currentTarget;
  btn.disabled = true;
  $('#telegram-bot-save-result').textContent = 'Validando o bot e registrando o webhook…';
  try {
    const r = await api('/api/admin/integrations/telegram-bot',
      {method:'POST', body:JSON.stringify({token:$('#set-telegram-token').value})});
    $('#telegram-bot-save-result').textContent = r.message;
    msg('Bot do Telegram salvo.');
    await loadSettings('telegram_bot'); await loadTelegramBot();
  } catch (err) { $('#telegram-bot-save-result').textContent = err.message; }
  finally { btn.disabled = false; }
});
$('#telegram-bot-test-btn').addEventListener('click', async () => {
  $('#telegram-bot-test-result').textContent = 'Testando…';
  try {
    const r = await api('/api/admin/integrations/telegram-bot/test', {method:'POST'});
    $('#telegram-bot-test-result').textContent = r.message;
  } catch (err) { $('#telegram-bot-test-result').textContent = err.message; }
});
$('#telegram-bot-remove-btn').addEventListener('click', async () => {
  if (!confirm('Remover o bot do Telegram? O webhook é desativado e os avisos pelo bot central param.')) return;
  try {
    const r = await api('/api/admin/integrations/telegram-bot', {method:'DELETE'});
    $('#telegram-bot-save-result').textContent = r.message;
    await loadSettings('telegram_bot'); await loadTelegramBot();
  } catch (err) { $('#telegram-bot-save-result').textContent = err.message; }
});
$('#fut-api-test-btn').addEventListener('click', async () => {
  $('#fut-api-test-result').textContent = 'Testando…';
  try {
    const r = await api('/api/admin/integrations/fut-api/test', {method:'POST'});
    $('#fut-api-test-result').textContent = r.message;
  } catch (err) { $('#fut-api-test-result').textContent = err.message; }
});
$('#mp-test-btn').addEventListener('click', async () => {
  $('#mp-test-result').textContent = 'Testando…';
  try {
    const r = await api('/api/admin/integrations/mercadopago/test', {method:'POST'});
    $('#mp-test-result').textContent =
      r.message + (r.account && r.account.nickname ? ` Conta: ${r.account.nickname}.` : '');
  } catch (err) { $('#mp-test-result').textContent = err.message; }
});
$('#evo-test-btn').addEventListener('click', async () => {
  $('#evo-test-result').textContent = 'Testando…';
  try {
    const r = await api('/api/admin/integrations/evolution/test', {method:'POST'});
    $('#evo-test-result').textContent = r.message;
  } catch (err) { $('#evo-test-result').textContent = err.message; }
});
$('#evo-test-msg-btn').addEventListener('click', async () => {
  $('#evo-test-msg-result').textContent = 'Enviando…';
  try {
    const r = await api('/api/admin/integrations/evolution/test-message',
      {method:'POST', body:JSON.stringify({number:$('#evo-test-number').value})});
    $('#evo-test-msg-result').textContent = r.message;
  } catch (err) { $('#evo-test-msg-result').textContent = err.message; }
});
$('#evo-qrcode-btn').addEventListener('click', async () => {
  $('#evo-status-result').textContent = 'Gerando QR Code…';
  try {
    const r = await api('/api/admin/integrations/evolution/qrcode', {method:'POST'});
    $('#evo-status-result').textContent = r.message;
    if (r.qrcode_base64) {
      $('#evo-qrcode-img').src = r.qrcode_base64;
      $('#evo-qrcode-msg').textContent = r.message;
      $('#evo-qrcode-box').classList.remove('hidden');
      startEvoQrRefresh();
    } else {
      stopEvoQrRefresh();
      $('#evo-qrcode-box').classList.add('hidden');
    }
  } catch (err) { $('#evo-status-result').textContent = err.message; }
});
// O QR Code de pareamento vence em poucos segundos: enquanto a
// instância não conectar, busca um QR novo sozinho a cada 25 s e
// para de atualizar quando conectar.
let evoQrTimer = null;
let evoQrBusy = false;
const EVO_QR_NOTE = 'QR Code válido por poucos segundos — ele se atualiza sozinho aqui. Escaneie com o WhatsApp do número dedicado.';
function stopEvoQrRefresh() {
  if (evoQrTimer) { clearInterval(evoQrTimer); evoQrTimer = null; }
  const note = $('#evo-qrcode-refresh');
  if (note) note.textContent = '';
}
function startEvoQrRefresh() {
  stopEvoQrRefresh();
  const note = $('#evo-qrcode-refresh');
  if (note) note.textContent = EVO_QR_NOTE;
  evoQrTimer = setInterval(refreshEvoQr, 25000);
}
async function refreshEvoQr() {
  if (evoQrBusy) return;
  if ($('#sec-integrations').classList.contains('hidden')) {
    stopEvoQrRefresh();
    return;
  }
  evoQrBusy = true;
  const note = $('#evo-qrcode-refresh');
  if (note) note.textContent = 'Atualizando o QR Code…';
  try {
    const r = await api('/api/admin/integrations/evolution/qrcode', {method:'POST'});
    if (r.state === 'open' || !r.qrcode_base64) {
      stopEvoQrRefresh();
      $('#evo-qrcode-box').classList.add('hidden');
      $('#evo-status-result').textContent = r.message || 'WhatsApp conectado.';
      return;
    }
    $('#evo-qrcode-img').src = r.qrcode_base64;
    $('#evo-qrcode-msg').textContent = r.message;
    if (note) note.textContent = EVO_QR_NOTE;
  } catch (err) {
    if (note) note.textContent =
      `Não consegui atualizar o QR Code agora (${err.message}). Tentando de novo em instantes…`;
  } finally { evoQrBusy = false; }
}
$('#evo-status-btn').addEventListener('click', async () => {
  $('#evo-status-result').textContent = 'Consultando…';
  try {
    const r = await api('/api/admin/integrations/evolution/status');
    $('#evo-status-result').textContent =
      `${r.message} Na fila: ${r.queued}. Enviadas hoje: ${r.sent_today}` +
      (r.daily_limit ? ` de ${r.daily_limit}.` : '.');
  } catch (err) { $('#evo-status-result').textContent = err.message; }
});
$('#evo-process-btn').addEventListener('click', async () => {
  $('#evo-status-result').textContent = 'Enviando pendentes…';
  try {
    const r = await api('/api/admin/integrations/evolution/process-queue', {method:'POST'});
    $('#evo-status-result').textContent = r.message;
  } catch (err) { $('#evo-status-result').textContent = err.message; }
});
$('#email-test-btn').addEventListener('click', async () => {
  $('#email-test-result').textContent = 'Enviando…';
  try {
    const r = await api('/api/admin/integrations/email/test',
      {method:'POST', body:JSON.stringify({email:$('#email-test-to').value})});
    $('#email-test-result').textContent = r.message;
  } catch (err) { $('#email-test-result').textContent = err.message; }
});
$('#email-status-btn').addEventListener('click', async () => {
  $('#email-status-result').textContent = 'Consultando…';
  try {
    const r = await api('/api/admin/integrations/email/status');
    $('#email-status-result').textContent =
      `${r.message} Na fila: ${r.queued}.`;
  } catch (err) { $('#email-status-result').textContent = err.message; }
});
$('#email-process-btn').addEventListener('click', async () => {
  $('#email-status-result').textContent = 'Enviando pendentes…';
  try {
    const r = await api('/api/admin/integrations/email/process-queue', {method:'POST'});
    $('#email-status-result').textContent = r.message;
  } catch (err) { $('#email-status-result').textContent = err.message; }
});
async function loadMessages() {
  const {messages} = await api('/api/admin/messages');
  $('#messages-body').innerHTML = messages.map(m => `<tr><td>${fmtDate(m.created_at)}</td>
    <td>${esc(m.channel)}</td><td>${esc(m.marco)}</td><td>${esc(m.destination)}</td>
    <td><span class="badge ${m.status}">${STATUS[m.status]||m.status}</span></td>
    <td>${esc(m.detail)}${m.last_error ? `<br><span class="muted">${esc(m.last_error)}${m.attempts ? ` (tentativas: ${m.attempts})` : ''}</span>` : ''}</td></tr>`).join('')
    || '<tr><td colspan="6" class="muted">Nenhuma mensagem registrada.</td></tr>';
  const {audit} = await api('/api/admin/audit');
  $('#audit-body').innerHTML = audit.map(a => `<tr><td>${fmtDate(a.created_at)}</td>
    <td>${esc(a.actor)}</td><td>${esc(a.action)}</td><td>${esc(a.detail)}</td></tr>`).join('')
    || '<tr><td colspan="4" class="muted">Nenhuma ação registrada.</td></tr>';
}
async function loadProfile() {
  const me = await api('/api/admin/me');
  $('#profile-email').value = me.email || '';
  $('#profile-state').textContent = me.email
    ? `Você entra com o e-mail ${me.email}. Se esquecer a senha, use "Esqueci minha senha" na tela de login.`
    : 'Você ainda não tem e-mail cadastrado e está entrando pelo usuário antigo. Cadastre um e-mail válido abaixo para passar a entrar com ele e poder recuperar a senha.';
}
$('#profile-email-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#profile-error').textContent = '';
  try {
    const r = await api('/api/admin/me/email', {method:'POST',
      body:JSON.stringify({email:$('#profile-email').value,
                           password:$('#profile-pass').value})});
    $('#profile-pass').value = '';
    $('#admin-name').textContent = r.admin.email || r.admin.username;
    msg(r.message); await loadProfile();
  } catch (err) { $('#profile-error').textContent = err.message; }
});
$('#login-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#login-error').textContent = '';
  try {
    const r = await api('/api/admin/login', {method:'POST',
      body:JSON.stringify({email:$('#login-email').value, password:$('#login-pass').value})});
    enterAdmin(r);
  } catch (err) { $('#login-error').textContent = err.message; }
});
$('#forgot-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#forgot-error').textContent = ''; $('#forgot-msg').textContent = '';
  try {
    const r = await api('/api/admin/forgot-password', {method:'POST',
      body:JSON.stringify({email:$('#forgot-email').value})});
    $('#forgot-msg').textContent = r.message;
  } catch (err) { $('#forgot-error').textContent = err.message; }
});
let RESET_TOKEN = '';
$('#reset-form').addEventListener('submit', async e => {
  e.preventDefault(); $('#reset-error').textContent = ''; $('#reset-msg').textContent = '';
  if ($('#reset-pass').value !== $('#reset-pass2').value) {
    $('#reset-error').textContent = 'As senhas não conferem.'; return;
  }
  try {
    const r = await api('/api/admin/reset-password', {method:'POST',
      body:JSON.stringify({token:RESET_TOKEN, password:$('#reset-pass').value})});
    $('#reset-msg').textContent = r.message;
    setTimeout(() => showAuthView('login'), 1200);
  } catch (err) { $('#reset-error').textContent = err.message; }
});
function showAuthView(name) {
  for (const v of ['login','forgot','reset'])
    $('#view-'+v).classList.toggle('hidden', v !== name);
}
$('#logout-btn').addEventListener('click', async () => {
  await api('/api/admin/logout', {method:'POST'}); location.reload();
});
function enterAdmin(me) {
  $('#admin-name').textContent = me.email || me.username;
  for (const v of ['login','forgot','reset'])
    $('#view-'+v).classList.add('hidden');
  $('#view-app').classList.remove('hidden');
  showSection('dashboard');
  refreshSuggestionsBadge();
  if (!me.email)
    msg('Cadastre seu e-mail em "Minha conta" para entrar com ele e poder recuperar a senha.');
}
(async () => {
  // Link do e-mail de recuperação: ?reset_token=... (o token sai
  // da barra de endereço assim que é lido).
  const params = new URLSearchParams(location.search);
  RESET_TOKEN = params.get('reset_token') || '';
  if (RESET_TOKEN) {
    history.replaceState(null, '', location.pathname);
    showAuthView('reset');
    return;
  }
  try { const me = await api('/api/admin/me'); enterAdmin(me); }
  catch (e) { /* tela de login */ }
})();

/* Sugestões dos clientes: chegam do botão flutuante no painel. */
const SUGGESTION_STATUS = {new:'Nova', read:'Lida', reviewing:'Em análise', done:'Feita', discarded:'Descartada'};
function updateSuggestionsBadge(counts) {
  const badge = $('#suggestions-badge');
  const n = (counts && counts.new) || 0;
  badge.textContent = n;
  badge.classList.toggle('hidden', !n);
}
async function refreshSuggestionsBadge() {
  try {
    const r = await api('/api/admin/suggestions?status=new');
    updateSuggestionsBadge(r.counts);
  } catch { /* contador é só um aviso */ }
}
async function loadSuggestions() {
  const filter = $('#suggestions-filter').value;
  const r = await api('/api/admin/suggestions' + (filter ? '?status=' + filter : ''));
  updateSuggestionsBadge(r.counts);
  const c = r.counts || {};
  $('#suggestions-counts').textContent =
    `${c.new || 0} nova(s) · ${c.read || 0} lida(s) · ${c.reviewing || 0} em análise · ${c.done || 0} feita(s) · ${c.discarded || 0} descartada(s)`;
  $('#suggestions-list').innerHTML = (r.suggestions || []).map(s => `
    <div class="card suggestion-card">
      <div class="row" style="justify-content:space-between;align-items:flex-start">
        <span class="suggestion-who"><b>${esc(s.account_name || 'Sem cliente vinculado')}</b>
          ${s.account_email ? '· ' + esc(s.account_email) : ''}
          · painel <b>${esc(s.panel_code || s.panel_id)}</b>
          · ${s.created_at ? new Date(s.created_at).toLocaleString('pt-BR') : ''}</span>
        <select onchange="setSuggestionStatus(${s.id}, this.value)" aria-label="Status da sugestão">
          ${Object.entries(SUGGESTION_STATUS).map(([v, label]) =>
            `<option value="${v}" ${v === s.status ? 'selected' : ''}>${label}</option>`).join('')}
        </select>
      </div>
      <p class="suggestion-text">${esc(s.text)}</p>
    </div>`).join('')
    || '<div class="card"><p class="muted" style="margin:0">Nenhuma sugestão por aqui ainda.</p></div>';
}
async function setSuggestionStatus(id, status) {
  try {
    await api('/api/admin/suggestions/' + id, {method:'PUT', body:JSON.stringify({status})});
    msg('Sugestão marcada como ' + (SUGGESTION_STATUS[status] || status) + '.');
    await loadSuggestions();
  } catch (e) { msg(e.message); }
}
$('#suggestions-filter').addEventListener('change', () =>
  loadSuggestions().catch(e => msg(e.message)));

/* Novidades: cadastro no admin, para todos ou painel de teste. */
async function loadReleaseNotes() {
  const r = await api('/api/admin/release-notes');
  $('#news-panel').innerHTML = (r.panels || []).map(p =>
    `<option value="${p.id}">${esc(p.code)}</option>`).join('');
  $('#news-admin-list').innerHTML = (r.notes || []).map(n => `
    <div class="card suggestion-card">
      <div class="row" style="justify-content:space-between;align-items:flex-start">
        <span><b>${esc(n.title)}</b> · ${n.published_at ? new Date(n.published_at).toLocaleDateString('pt-BR') : ''}
        · ${n.audience === 'all' ? 'todos os painéis' : 'só teste: ' + esc(n.panel_code || n.panel_id)}
        · ${n.reads || 0} leitura(s)</span>
        <span class="row">
          ${n.audience === 'panel' ? `<button class="btn secondary small" onclick="publishNoteAll(${n.id})">Liberar para todos</button>` : ''}
          <button class="btn secondary small" onclick="deleteNote(${n.id})">Apagar</button>
        </span>
      </div>
      <p class="suggestion-text">${esc(n.body)}</p>
    </div>`).join('')
    || '<div class="card"><p class="muted" style="margin:0">Nenhuma novidade cadastrada ainda.</p></div>';
}
async function publishNoteAll(id) {
  try {
    await api('/api/admin/release-notes/' + id + '/publish-all', {method:'POST'});
    msg('Novidade liberada para todos os painéis.');
    await loadReleaseNotes();
  } catch (e) { msg(e.message); }
}
async function deleteNote(id) {
  if (!confirm('Apagar esta novidade? Ela some do painel dos clientes.')) return;
  try {
    await api('/api/admin/release-notes/' + id, {method:'DELETE'});
    msg('Novidade apagada.');
    await loadReleaseNotes();
  } catch (e) { msg(e.message); }
}
$('#news-form').addEventListener('submit', async e => {
  e.preventDefault();
  $('#news-error').textContent = '';
  const audience = $('#news-audience').value;
  try {
    await api('/api/admin/release-notes', {method:'POST', body:JSON.stringify({
      title: $('#news-title').value, body: $('#news-body').value,
      audience, panel_id: audience === 'panel' ? Number($('#news-panel').value) : null,
      published_at: $('#news-date').value || null})});
    $('#news-title').value = ''; $('#news-body').value = '';
    msg(audience === 'all' ? 'Novidade publicada para todos.'
                           : 'Novidade publicada só para o painel de teste.');
    await loadReleaseNotes();
  } catch (err) { $('#news-error').textContent = err.message; }
});
