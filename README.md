# Equilibra

Aplicativo web de organização financeira pessoal.

## Deploy

A aplicação usa FastAPI e PostgreSQL; o Dockerfile executa as migrações e inicia o servidor. Para a implantação pública, configure `APP_ENV=production`, `DATABASE_URL`, `EQUILIBRA_JWT_SECRET` e `FORWARDED_ALLOW_IPS`. Cadastro público permanece desativado por padrão. Cotações externas permanecem desativadas em produção até a configuração de um provedor com licença adequada.
