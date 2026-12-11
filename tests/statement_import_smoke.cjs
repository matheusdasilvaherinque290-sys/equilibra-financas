const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const source = fs.readFileSync('app.js', 'utf8');
const names = [
  'parseAmount', 'inferCategory', 'normalizeStatementDate', 'parseDelimitedText',
  'statementDelimiter', 'statementCandidate', 'markStatementDuplicates', 'readStatementText',
  'parseCsvStatement', 'parseOfxStatement', 'normalizeMarketSymbol'
];
const functions = source.split(/\r?\n/).filter(line => names.some(name => line.startsWith(`function ${name}(`)) || line.startsWith('async function readStatementText(') || line.startsWith('async function readPdf(')).join('\n');
function importer(transactions = []) {
  const pdfjsLib={GlobalWorkerOptions:{},getDocument:()=>({promise:Promise.resolve({numPages:1,getPage:async()=>({getTextContent:async()=>({items:[{str:'01/12/2026',transform:[1,0,0,1,0,100]},{str:'Supermercado',transform:[1,0,0,1,120,100]},{str:'- R$ 123,45',transform:[1,0,0,1,280,100]}]})})})})};
  const elements={statementStatus:{textContent:'',className:''},statementReview:{innerHTML:''}};
  const context = { data: { transactions }, TextDecoder, window:{pdfjsLib},pdfjsLib,status:elements.statementStatus,review:elements.statementReview,pdfRows:[],renderPdfReview(){context.reviewRendered=true},uid: (() => { let id = 0; return () => `import-${++id}`; })() };
  vm.createContext(context);
  vm.runInContext(functions, context);
  return context;
}

test('lê CSV brasileiro com débito e crédito, acentos e aspas', () => {
  const context = importer();
  const rows = context.parseCsvStatement('Data;Histórico;Crédito (R$);Débito (R$);Saldo\n01/12/2026;"Salário; empresa";5.000,00;;5.000,00\n02/12/2026;Supermercado;;123,45;4.876,55');
  assert.equal(rows.length, 2);
  assert.equal(rows[0].date, '2026-12-01');
  assert.equal(rows[0].amount, 5000);
  assert.equal(rows[0].type, 'income');
  assert.equal(rows[1].amount, 123.45);
  assert.equal(rows[1].type, 'expense');
  assert.equal(rows[1].category, 'Alimentação');
});

test('lê CSV com valores assinados e marca descrição sem classificação certa para revisão', () => {
  const rows = importer().parseCsvStatement('date,description,amount\n2026-12-01,Salário,"R$ 4.200,00"\n2026-12-02,Movimentação,"1.234,56"');
  assert.equal(rows[0].type, 'income');
  assert.equal(rows[0].amount, 4200);
  assert.equal(rows[1].amount, 1234.56);
  assert.equal(rows[1].ambiguous, true);
  assert.equal(rows[1].needsClassification, true);
});

test('lê OFX em formato SGML, respeita valores negativos e ignora bloco de saldo', () => {
  const text = '<OFX><BANKTRANLIST><STMTTRN><TRNTYPE>DEBIT<DTPOSTED>20261202120000[-3:BRT]<TRNAMT>-45.90<NAME>UBER TRIP<\/STMTTRN><STMTTRN><TRNTYPE>CREDIT<DTPOSTED>20261203100000<TRNAMT>500.00<NAME>PIX RECEBIDO<\/STMTTRN><\/BANKTRANLIST><\/OFX>';
  const rows = importer().parseOfxStatement(text);
  assert.equal(rows.length, 2);
  assert.equal(rows[0].date, '2026-12-02');
  assert.equal(rows[0].amount, 45.9);
  assert.equal(rows[0].type, 'expense');
  assert.equal(rows[1].type, 'income');
});

test('extrai movimento de PDF textual e orienta quando o arquivo não tem texto para OCR', async () => {
  const context=importer();
  await context.readPdf({type:'application/pdf',name:'extrato.pdf',arrayBuffer:async()=>new ArrayBuffer(0)});
  assert.equal(context.pdfRows.length,1);
  assert.equal(context.pdfRows[0].date,'2026-12-01');
  assert.equal(context.pdfRows[0].amount,123.45);
  assert.equal(context.pdfRows[0].type,'expense');
  assert.equal(context.pdfRows[0].category,'Alimentação');
  assert.equal(context.reviewRendered,true);
  assert.match(context.status.textContent,/Confira tipo, categoria e valores/);

  context.pdfjsLib.getDocument=()=>({promise:Promise.resolve({numPages:1,getPage:async()=>({getTextContent:async()=>({items:[]})})})});
  await context.readPdf({type:'application/pdf',name:'escaneado.pdf',arrayBuffer:async()=>new ArrayBuffer(0)});
  assert.match(context.status.textContent,/exigem OCR/);
});

test('marca duplicatas existentes e repetidas no mesmo arquivo', () => {
  const existing = [{ date: '2026-12-01', amount: 12.5, description: 'Cafe' }];
  const context = importer(existing);
  const rows = context.parseCsvStatement('data;descricao;valor\n01/12/2026;Cafe;12,50\n01/12/2026;Padaria;5,00\n01/12/2026;Padaria;5,00');
  assert.equal(rows[0].duplicate, true);
  assert.equal(rows[1].duplicate, false);
  assert.equal(rows[2].duplicate, true);
});

test('rejeita cabeçalho não reconhecido e data impossível', () => {
  assert.throws(() => importer().parseCsvStatement('produto,quantidade\nCaneta,1'), /Não reconheci as colunas/);
  assert.equal(importer().normalizeStatementDate('31/02/2026'), '');
});

test('decodifica CSV de banco em Windows-1252 e UTF-16 com BOM', async () => {
  const context = importer();
  const cp1252 = Buffer.from('Data;Descrição;Valor\n01/12/2026;Salário;100,00', 'latin1');
  const utf16 = Buffer.concat([Buffer.from([0xff, 0xfe]), Buffer.from('Data;Descrição;Valor\n01/12/2026;Salário;200,00', 'utf16le')]);
  const read = bytes => context.readStatementText({ arrayBuffer: async () => bytes.buffer.slice(bytes.byteOffset, bytes.byteOffset + bytes.byteLength) });
  assert.match(await read(cp1252), /Salário/);
  assert.match(await read(utf16), /Salário/);
  assert.equal(context.parseCsvStatement(await read(cp1252))[0].amount, 100);
  assert.equal(context.parseCsvStatement(await read(utf16))[0].amount, 200);
});

test('completa o sufixo da B3 sem alterar tickers internacionais', () => {
  const context = importer();
  assert.equal(context.normalizeMarketSymbol(' petr4 '), 'PETR4.SA');
  assert.equal(context.normalizeMarketSymbol('BOVA11'), 'BOVA11.SA');
  assert.equal(context.normalizeMarketSymbol('AAPL'), 'AAPL');
  assert.equal(context.normalizeMarketSymbol('BTC-USD'), 'BTC-USD');
});

