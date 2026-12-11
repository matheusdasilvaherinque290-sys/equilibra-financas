'use strict';
const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const app = fs.readFileSync('app.js', 'utf8');
const html = fs.readFileSync('index.html', 'utf8');
const appBlock = app.split(/\r?\n/).filter(line =>
  line.startsWith('let backupObjectUrl=') ||
  line.startsWith('function setBackupStatus') ||
  line.startsWith('function downloadBackup') ||
  line.startsWith('function validBackup') ||
  line.startsWith('async function restoreBackupFile')
).join('\n');

function backupContext(options = {}) {
  let createdBlob = null;
  let clicks = 0;
  let renders = 0;
  let saved = 0;
  const scheduled = [];
  const statuses = [];
  const toasts = [];
  const revoked = [];
  const fallback = { href: '', download: '', hidden: true, textContent: '', setAttribute() {} };
  const elements = {
    backupDownloadLink: fallback,
    backupStatus: { textContent: '', className: '' }
  };
  const document = {
    getElementById(id) { return elements[id] || (elements[id] = { textContent: '', className: '' }); },
    createElement() { return { style: {}, setAttribute() {}, click() { clicks++; }, remove() {} }; },
    body: { append() {} }
  };
  class FakeBlob {
    constructor(parts, meta) { this.text = parts.join(''); this.type = meta.type; createdBlob = this; }
  }
  const url = {
    createObjectURL(blob) { createdBlob = blob; return 'blob:test'; },
    revokeObjectURL(value) { revoked.push(value); }
  };
  const context = {
    Blob: FakeBlob, URL: url, document, setTimeout(fn, ms) { scheduled.push({ fn, ms }); return scheduled.length; },
    structuredClone, localISO(date = new Date()) { const d = new Date(date); return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}-${String(d.getDate()).padStart(2, '0')}`; },
    data: options.data || { transactions: [], goals: [], investments: [], debts: [], skippedOccurrences: [] },
    snapshotData() { return structuredClone(context.data); }, confirm() { return options.confirm ?? true; },
    normalizeData(value) { return structuredClone(value); }, marketPortfolio: null, marketLastFetch: 0,
    expandRecurring() {}, save() { saved++; return options.saveOk !== false; }, render() { renders++; },
    countSnapshot(value) { return ['transactions', 'goals', 'investments', 'debts'].reduce((n, key) => n + (value[key] || []).length, 0); },
    toast(message) { toasts.push(message); }, statuses, toasts
  };
  vm.createContext(context);
  vm.runInContext(appBlock, context);
  context.metrics = { getCreated: () => createdBlob, getClicks: () => clicks, getScheduled: () => scheduled, getRevoked: () => revoked, getRenders: () => renders, getSaved: () => saved, fallback, elements };
  return context;
}

const sample = {
  transactions: [{ id: 't1', description: 'Aluguel', amount: 1200, type: 'expense', date: '2026-12-01' }],
  goals: [{ id: 'g1', name: 'Reserva', target: 5000, saved: 250 }],
  investments: [], debts: [], skippedOccurrences: []
};

test('valida backup atual e mantém compatibilidade com versão 1', () => {
  const context = backupContext();
  assert.equal(context.validBackup(sample), true);
  assert.equal(context.validBackup({ ...sample, backupVersion: 1 }), true);
  assert.equal(context.validBackup({ ...sample, format: 'equilibra-backup', backupVersion: 2 }), true);
});

test('recusa formato, data e valores inválidos', () => {
  const context = backupContext();
  assert.equal(context.validBackup({ ...sample, format: 'outro-app' }), false);
  assert.equal(context.validBackup({ ...sample, transactions: [{ ...sample.transactions[0], date: '2026-02-30' }] }), false);
  assert.equal(context.validBackup({ ...sample, transactions: [{ ...sample.transactions[0], type: 'gift' }] }), false);
  assert.equal(context.validBackup({ ...sample, goals: [{ name: 'Reserva', target: 0, saved: 0 }] }), false);
});

test('gera arquivo JSON e deixa link manual de download disponível', () => {
  const context = backupContext({ data: sample });
  assert.equal(context.downloadBackup(), true);
  assert.equal(context.metrics.getClicks(), 1);
  assert.equal(context.metrics.fallback.hidden, false);
  assert.match(context.metrics.fallback.download, /equilibra-backup-\d{4}-\d{2}-\d{2}\.json/);
  const backup = JSON.parse(context.metrics.getCreated().text);
  assert.equal(backup.format, 'equilibra-backup');
  assert.equal(backup.backupVersion, 2);
  assert.equal(backup.transactions.length, 1);
  assert.match(context.metrics.elements.backupStatus.textContent, /Se o download não iniciar/);
});

test('restaura backup válido, salva os dados e informa o resultado', async () => {
  const context = backupContext({ data: { transactions: [], goals: [], investments: [], debts: [] } });
  assert.equal(await context.restoreBackupFile({ text: async () => JSON.stringify(sample) }), true);
  assert.equal(context.data.transactions[0].description, 'Aluguel');
  assert.equal(context.metrics.getSaved(), 1);
  assert.equal(context.metrics.getRenders(), 1);
  assert.match(context.metrics.elements.backupStatus.textContent, /2 registro/);
});

test('não altera dados quando o arquivo é inválido ou não salvo', async () => {
  const invalid = backupContext({ data: sample });
  assert.equal(await invalid.restoreBackupFile({ text: async () => JSON.stringify({ ...sample, format: 'wrong' }) }), false);
  assert.equal(invalid.data.transactions[0].description, 'Aluguel');
  const noStorage = backupContext({ data: { transactions: [], goals: [], investments: [], debts: [] }, saveOk: false });
  assert.equal(await noStorage.restoreBackupFile({ text: async () => JSON.stringify(sample) }), false);
  assert.equal(noStorage.data.transactions.length, 0);
  assert.match(noStorage.metrics.elements.backupStatus.textContent, /Não foi possível salvar/);
});

function apiContext(queue, initialUser = 'u1') {
  const calls = [];
  const activated = [];
  let rendered = 0;
  const context = {
    syncTimer: 1, syncToken: 'old', syncUser: { id: initialUser, email: initialUser + '@example.com' },
    syncReady: true, syncConflict: false, syncDirty: true, syncPending: true, syncRevision: 4,
    latestCloud: {}, data: { transactions: [{ description: 'private' }] },
    fetch: async (path, options = {}) => {
      calls.push({ path, options });
      const next = queue.shift();
      return { status: next.status, ok: next.status >= 200 && next.status < 300, json: async () => next.body };
    },
    clearTimeout() {},
    activateUser(user) { activated.push(user.id); context.syncUser = user; context.data = { transactions: [{ description: 'for ' + user.id }] }; },
    readLocalData() { return { transactions: [{ description: 'anonymous' }] }; },
    render() { rendered++; }, setAccountPanel() {}, setAccountStatus() {}, calls, activated,
    getRendered() { return rendered; }
  };
  vm.createContext(context);
  const functions = app.split(/\r?\n/).filter(line => line.startsWith('async function refreshAccess') || line.startsWith('async function apiCall')).join('\n');
  vm.runInContext(functions, context);
  return context;
}

test('renova sessão expirada na mesma conta e repete a chamada autenticada', async () => {
  const context = apiContext([
    { status: 401, body: {} },
    { status: 200, body: { access_token: 'fresh', user: { id: 'u1', email: 'u1@example.com' } } },
    { status: 200, body: { ok: true } }
  ]);
  const response = await context.apiCall('/api/v1/sync');
  assert.equal(response.status, 200);
  assert.equal(context.calls.length, 3);
  assert.equal(context.calls[0].options.headers.Authorization, 'Bearer old');
  assert.equal(context.calls[1].path, '/api/v1/auth/refresh');
  assert.equal(context.calls[2].options.headers.Authorization, 'Bearer fresh');
});

test('não envia lançamentos para outra conta aberta em uma segunda aba', async () => {
  const context = apiContext([
    { status: 401, body: {} },
    { status: 200, body: { access_token: 'other', user: { id: 'u2', email: 'u2@example.com' } } }
  ]);
  await assert.rejects(() => context.apiCall('/api/v1/sync'), /mudou em outra aba/);
  assert.equal(context.calls.length, 2);
  assert.deepEqual(context.activated, ['u2']);
});

test('expiração sem renovação troca de volta para os dados anônimos do aparelho', async () => {
  const context = apiContext([{ status: 401, body: {} }, { status: 401, body: {} }]);
  const response = await context.apiCall('/api/v1/sync');
  assert.equal(response.status, 401);
  assert.equal(context.syncUser, null);
  assert.equal(context.syncReady, false);
  assert.equal(context.data.transactions[0].description, 'anonymous');
  assert.equal(context.getRendered(), 1);
});

test('restaura o painel de entrada, inclui backup e mantém o layout móvel anterior', () => {
  const marker = '<script src="https://cdnjs.cloudflare.com/ajax/libs/pdf.js/3.11.174/pdf.min.js"></script><script>';
  const start = html.indexOf(marker) + marker.length;
  const end = html.lastIndexOf('</script>');
  assert.equal(html.slice(start, end).trim(), app.trim());
  assert.match(html, /^<!doctype html>\s*<html lang="pt-BR">\s*<head>/i);
  assert.match(html, /<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">/);
  assert.doesNotMatch(html.slice(0, 300), /s!docdype|hhtml|shead|vdewport|wddth/);
  assert.match(html, /@media\(max-width:720px\)/);
  assert.match(html, /id="page-home"/);
  assert.match(html, /id="backupStatus"/);
  assert.match(html, /id="appVersion"[^>]*>Equilibra · versão 1\.2\.0/);
  assert.doesNotMatch(html, /chartToggle|Mobile refinement: one typographic voice/);
});

test('não oferece cotações automáticas na publicação sem fonte licenciada', () => {
  const server = fs.readFileSync('server.py', 'utf8');
  assert.match(app, /async function startEquilibra\(\).*await refreshMarket\(\)/);
  assert.match(app, /setInterval\(refreshMarketIfStale,60\*1000\)/);
  assert.match(app, /marketDataAvailable&&document\.visibilityState/);
  assert.match(app, /if\(!marketDataAvailable\).*Cotações automáticas estão indisponíveis/);
  assert.match(app, /marketDataAvailable=status\?\.market_data_available===true/);
  assert.match(app, /marketLastAttempt>=16\*60\*1000/);
  assert.match(server, /CACHE_SECONDS = 15 \* 60/);
  assert.match(server, /APP_ENV.*production/);
  assert.match(server, /desativadas no modo de produção/);
  assert.match(server, /market_data_available.*False/);
  assert.match(html, /Acompanhamento da carteira/);
});

test('não chama o provedor de mercado quando cotações estão indisponíveis', async () => {
  const renderStart=app.indexOf('function renderMarketPanel('),refreshStart=app.indexOf('async function refreshMarket(',renderStart),refreshEnd=app.indexOf('\nfunction refreshMarketIfStale(',refreshStart);
  const sources=app.slice(renderStart,refreshStart)+app.slice(refreshStart,refreshEnd);
  const elements={};
  const document={querySelectorAll(){return []},getElementById(id){return elements[id]||(elements[id]={textContent:'',className:'',innerHTML:'',hidden:false,classList:{remove(){}}})}};
  let fetches=0;
  const context={document,marketDataAvailable:false,marketBusy:false,marketPortfolio:null,marketError:'',marketAssets(){return []},fetch(){fetches++},render(){}};
  vm.createContext(context);
  vm.runInContext(sources,context);
  await context.refreshMarket();
  assert.equal(fetches,0);
  assert.equal(elements.refreshMarket.hidden,true);
  assert.match(elements.marketStatus.textContent,/indisponíveis nesta versão/);
  assert.equal(elements.marketMetrics.innerHTML,'');
  assert.equal(elements.marketQuotes.innerHTML,'');
});

test('deixa observações financeiras proativas e guarda a IA generativa atrás de consentimento', () => {
  const api = fs.readFileSync('api.py', 'utf8');
  assert.match(html, /id="proactiveCoachTitle"/);
  assert.match(html, /id="proactiveEvidence"/);
  assert.match(html, /id="aiDataConsent" type="checkbox"/);
  assert.match(app, /function proactiveLocalAdvice\(\)/);
  assert.match(app, /function proactiveLocalEvidence\(\)/);
  assert.match(api, /registered_records_this_month/);
  assert.match(app, /ai_consent:aiConsentEnabled\(\)/);
  assert.match(api, /if body\.ai_consent and provider_enabled and os\.getenv\("OPENAI_API_KEY"/);
  assert.match(app, /consentTitle\.textContent=!assistantProviderAvailable\?/);
  assert.match(app, /checkbox\.disabled=!syncUser\|\|!syncReady\|\|\(!assistantProviderAvailable&&!checkbox\.checked\)/);
  assert.match(api, /"store": False/);
});

