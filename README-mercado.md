# Equilibra — gestão financeira inteligente

O Equilibra conserva o app web e sincroniza dados por conta. Investimentos podem ser anotados manualmente; cotações automáticas ficam desativadas em produção até que uma fonte licenciada seja contratada e testada. A área de orientação combina observações locais proativas com IA generativa opcional no servidor, sujeita à disponibilidade e aos créditos da API.

## Usar localmente no Windows

1. Instale Python 3.10 ou superior.
2. Extraia o pacote completo para uma pasta. O HTML sozinho não inclui o serviço de contas nem as cotações.
3. Execute `start_windows.bat`; aguarde a instalação das dependências.
4. Abra `http://127.0.0.1:8000` no mesmo computador.
5. Use **Entrar / sincronizar → Criar conta**. Uma senha de pelo menos 12 caracteres e consentimento explícito são necessários.

No macOS/Linux, crie o ambiente virtual, instale requirements.txt e execute start_mac_linux.sh conforme o sistema.

Para ativar a IA generativa, copie .env.example para .env e informe OPENAI_API_KEY. O modelo padrão é gpt-6-luna; é possível alterar com OPENAI_MODEL. Se os créditos acabarem, configure OPENAI_GENERATIVE_ENABLED=false para pausar chamadas e manter o consultor local. A API pode gerar cobrança separada da assinatura ChatGPT.

Sem conta ou conexão ao servidor, o consultor também responde neste aparelho com regras determinísticas baseadas nos lançamentos locais; nenhuma informação é enviada nessa resposta. A IA generativa continua dependendo de chave configurada no servidor, consentimento explícito e conta conectada.

O modo local usa SQLite em `equilibra.db` e cria uma chave privada persistente em `.equilibra_secret`. Não compartilhe esses arquivos: eles contêm os dados e a chave de sessão desse servidor. O ZIP distribuído não contém banco nem chave.

## Sincronização e conflitos

Com uma conta, transações, metas, investimentos, dívidas e previsões são enviadas ao servidor e persistidas em tabelas separadas. O token de acesso fica apenas na memória da página; o token renovável usa cookie HttpOnly, SameSite Strict e sessões revogáveis. Senhas são armazenadas com Argon2. Existe limite de sessões ativas, revisão otimista para detectar edições simultâneas, validação no servidor, limite de tamanho e exclusão de conta com confirmação de senha.

Se dados locais e da conta divergirem, o Equilibra não escolhe uma versão sozinho. Baixe um backup e escolha carregar a versão da conta ou substituir a conta com a cópia local. O modo offline mantém as alterações no navegador e tenta sincronizar quando a conexão volta.

O servidor iniciado pelos scripts locais escuta apenas em `127.0.0.1`; ele não sincroniza entre aparelhos pela rede. A sincronização entre dispositivos exige publicar a aplicação e o banco em uma infraestrutura HTTPS que você controle. Para isso há `Dockerfile`, `compose.yaml`, PostgreSQL e migração Alembic. Em produção, cadastros ficam bloqueados por padrão. E-mail verificado, recuperação de senha, provedor de autenticação gerenciado, proxy HTTPS, backups operacionais e limites de tentativas distribuídos ainda precisam ser decididos e configurados antes de abrir o cadastro ao público.

### Implantação própria (rascunho para revisão externa)

Use Docker Compose com PostgreSQL e um proxy TLS confiável na frente do app. Crie um `.env` local não versionado, com valores hexadecimais para evitar caracteres especiais em URLs:

```env
POSTGRES_PASSWORD=valor-aleatorio-longo
EQUILIBRA_JWT_SECRET=valor-hexadecimal-aleatorio-com-no-minimo-32-caracteres
ALLOW_SIGNUP=false
FORWARDED_ALLOW_IPS=127.0.0.1
```

Gere segredos com ferramentas seguras no host (`openssl rand -hex 32` ou equivalente). Ajuste `FORWARDED_ALLOW_IPS` para o endereço exato do proxy confiável. Não use `*` sem compreender a cadeia de proxies. A porta do serviço é exposta só em loopback no host. Configure domínio, TLS, firewall, backups criptografados e restauração testada antes de disponibilizar na internet.

O cadastro público permanece desabilitado por padrão em produção porque ainda não há verificação de e-mail nem recuperação segura de senha. `ALLOW_SIGNUP=true` é apenas para avaliação controlada, depois de revisar os riscos; não é uma configuração recomendada para lançamento comercial.

As migrações de banco ficam em `migrations/versions`; produção deve aplicá-las antes de receber tráfego. O app recusa SQLite e criação automática de tabelas em modo produção.

## Organização financeira

- Lançamentos distinguem entrada, despesa ou economia, despesa fixa/variável, prevista/realizada e recorrência semanal, quinzenal, mensal, trimestral, semestral ou anual.
- Regras recorrentes geram ocorrências previstas até 12 meses. Previsões não entram nos totais realizados. Uma previsão vencida é sinalizada separadamente.
- Metas incluem descrição, etapas marcáveis, prazo e histórico de evolução.
- Dívidas incluem saldo, juros mensais e pagamento mínimo informados pela pessoa. O consultor calcula cenários simples apenas quando esses dados existem e mostra suas hipóteses.
- A área de resumo identifica contas pendentes/vencidas, aumentos observáveis de categoria e saídas acima das entradas registradas. Alertas internos são deduplicados, atualizados a cada sincronização e reavaliados a cada seis horas. Não há push, SMS ou e-mail.
- A importação aceita PDF com texto selecionável, CSV e OFX/QFX de até 20 MB. O arquivo é lido no navegador, sem envio ao servidor; possíveis duplicatas e classificações incertas ficam desmarcadas para revisão. PDF escaneado como imagem ainda exige OCR; exporte do banco em CSV/OFX quando possível.

## Orientação financeira e IA

A Visão geral exibe observações automáticas locais sobre os registros, inclusive após novos lançamentos. Elas identificam padrões simples (por exemplo, mudança de despesas ou ausência de economias registradas) e indicam quando a conclusão depende de dados incompletos. Ao entrar na conta e autorizar a IA generativa na tela Resumo, o Equilibra pode criar uma observação conversacional automaticamente, além de responder perguntas. As análises são somente leitura e não recomendam compra ou venda de ativos.

A integração usa a Responses API no servidor, nunca expõe a chave no navegador e define store como falso. Para reduzir os dados enviados, a IA recebe apenas totais do período, totais por categoria, valores agregados de metas e dívidas; descrições de lançamentos, nomes de credores, e-mail e identificadores ficam fora da solicitação. A autorização é opcional, fica gravada por usuário neste navegador e pode ser revogada. Sem autorização, o consultor permanece no modo determinístico local/servidor.

A chave da API deve ser guardada no arquivo .env do operador; não coloque uma chave em HTML, JavaScript ou no ZIP compartilhado. A API pode gerar custos. Mesmo com armazenamento de respostas desativado, logs de monitoramento de abuso da OpenAI podem conter prompts e respostas e, por padrão, podem ser retidos por até 30 dias; consulte os controles de dados da API. A IA não controla lançamentos e não substitui aconselhamento profissional.

## Mercado e investimentos

No modo local de desenvolvimento, códigos brasileiros comuns da B3 (por exemplo, PETR4 e BOVA11) recebem automaticamente o sufixo .SA. O protótipo consulta preços diários ajustados com yfinance e calcula métricas históricas de risco. Esse provedor está desativado na publicação de produção; os usuários ainda podem registrar e atualizar valores manualmente. Os dados podem atrasar, falhar ou ser revistos; não há operação de ordens. O histórico conserva as quantidades atuais e não é o retorno pessoal da carteira. Cotações estrangeiras dependem da disponibilidade de câmbio. Dados podem atrasar, falhar ou ser revistos; não há operação de ordens.

O [yfinance](https://github.com/ranaroussi/yfinance) não é afiliado nem endossado pela Yahoo Finance; seu mantenedor indica uso pessoal/educacional e orienta consultar os termos da Yahoo para os dados. Por isso, o servidor recusa consultas de cotação em `APP_ENV=production` até que uma fonte licenciada e apropriada seja escolhida e revisada. O [Awesome Quant](https://github.com/wilsonfreitas/awesome-quant#portfolio-optimization--risk-analysis) é uma lista curada de referências, não uma biblioteca única; ela orienta a seleção de métricas de risco.

## Privacidade e limites operacionais

- Sem login, dados financeiros ficam no `localStorage` desse navegador. Com login, os dados também são armazenados no banco configurado pelo operador para sincronização.
- O HTML pode continuar sendo usado sem login para lançamentos e observações locais; cotações automáticas, conta e IA generativa dependem do servidor FastAPI. A IA só recebe dados agregados após autorização explícita.
- O botão **Excluir conta e dados sincronizados** apaga os registros do banco da aplicação; dados locais continuam no aparelho e devem ser removidos separadamente se desejado.
- Extratos PDF, CSV e OFX/QFX são processados no navegador e não são enviados ao backend pelo importador. O PDF.js e as fontes podem ser carregados de CDNs externas; a conexão usa navegador/internet.
- Plugins do ChatGPT não ficam disponíveis automaticamente para o site. O Acrobat conectado pode fazer OCR de arquivos anexados à conversa, mas não é chamado pelo Equilibra. A integração OpenFinancials disponível consulta dados de companhias e documentos regulatórios, não contas bancárias pessoais. Não foi encontrada uma integração bancária com API documentada e conectável ao projeto.
- Em produção, proteja o tráfego com TLS através de proxy confiável. Não exponha a porta interna sem controle de acesso.

## Testes

Instale dependências de desenvolvimento com `python -m pip install -r requirements-dev.txt` e execute `python -m pytest`. Os testes cobrem hash de senha, isolamento entre contas, conflitos de revisão, rotação/revogação de sessão, alertas, limites do consultor, consentimento explícito para IA e minimização do contexto enviado ao provedor. Os testes rápidos da interface ficam em tests/frontend_smoke.cjs e podem ser executados com Node.js.
