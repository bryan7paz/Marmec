# Guia de Deploy

## Pré-requisitos

- Python 3.12+
- pip
- Git
- (Opcional) PostgreSQL 16
- (Opcional) Docker + Docker Compose

## Setup Local (Desenvolvimento)

### 1. Clonar e configurar

```bash
git clone <repo-url>
cd regulatory-pipeline
python -m venv .venv
.venv\Scripts\activate          # Windows
# source .venv/bin/activate     # Linux/macOS

pip install -r requirements.txt
playwright install chromium
```

### 2. Configurar credenciais

```bash
cp config/secrets.env.example config/secrets.env
```

Editar `config/secrets.env`:

```env
# Banco de dados (SQLite local)
DATABASE_URL=sqlite:///./data/regulatory.db

# LLM (preencha ao menos um)
GOOGLE_API_KEY=sua_chave_aqui
NVIDIA_API_KEY=nvapi-sua_chave_aqui

# IMODOCS (opcional)
IMODOCS_USER=seu_login
IMODOCS_PASSWORD=sua_senha
```

### 3. Rodar

```bash
# Dashboard (port 8000)
python -m uvicorn api.main:app --port 8000 --reload

# Analisar um link (crawl + process)
python run_pipeline.py https://www.iacs.org.uk/ 2024-01-01 2024-12-31

# Processar fila apenas
python process_queue.py
```

Acessar: http://127.0.0.1:8000

---

## Deploy com Docker

### 1. Configurar

```bash
cp config/secrets.env.example config/secrets.env
# Editar secrets.env com suas credenciais
```

### 2. Subir com Docker Compose

```bash
docker compose up -d
```

Isso sobe:
- App na porta 8000
- PostgreSQL 16 na porta 5432

### 3. Verificar

```bash
docker compose logs -f app
```

---

## Deploy Manual (Produção)

### 1. Servidor

```bash
# Ubuntu/Debian
sudo apt update && sudo apt install python3.12 python3.12-venv postgresql

# Criar usuário e banco
sudo -u postgres psql
CREATE USER regulatory WITH PASSWORD 'sua_senha';
CREATE DATABASE regulatory OWNER regulatory;
\q
```

### 2. Aplicação

```bash
cd /opt
git clone <repo-url> regulatory-pipeline
cd regulatory-pipeline

python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
playwright install chromium
```

### 3. Configurar

```bash
cp config/secrets.env.example config/secrets.env
nano config/secrets.env
```

```env
DATABASE_URL=postgresql+psycopg2://regulatory:sua_senha@localhost:5432/regulatory
GOOGLE_API_KEY=sua_chave
API_KEY=gere_uma_chave_longa_e_aleatoria
ALLOWED_ORIGINS=https://regul.marmec.com.br
```

> **Obrigatório atrás do Nginx:** sem `API_KEY`, apenas conexões locais
> diretas são aceitas; requisições que chegam pelo proxy (com
> `X-Forwarded-For`) são bloqueadas com 503. O dashboard pede a chave na
> primeira chamada (ou aceite `https://regul.marmec.com.br/?key=SUA_CHAVE`,
> que remove a chave da URL após guardá-la no navegador).
>
> A chave salva pela tela de configurações passa a valer na requisição
> seguinte, sem reiniciar o serviço.
>
> Se houver CDN/balanceador na frente do Nginx, inclua as faixas em
> `TRUSTED_PROXIES` (aceita IP, CIDR e nome). Sem isso, o rate limit usa o IP
> do CDN e todos os clientes dividem a mesma cota.
>
> Se o PostgreSQL configurado em `DATABASE_URL` estiver fora do ar, a
> aplicação **não inicia** (fail-fast). Para cair em SQLite local apenas em
> desenvolvimento, defina `ALLOW_SQLITE_FALLBACK=true`.

### 4. Database

```bash
python -c "from api.database import Base, engine; Base.metadata.create_all(bind=engine)"
```

### 5. Serviço Systemd

```bash
sudo nano /etc/systemd/system/regulatory.service
```

```ini
[Unit]
Description=Regulatory Pipeline
After=network.target postgresql.service

[Service]
Type=simple
User=regulatory
WorkingDirectory=/opt/regulatory-pipeline
Environment=PATH=/opt/regulatory-pipeline/.venv/bin
ExecStart=/opt/regulatory-pipeline/.venv/bin/uvicorn api.main:app --host 127.0.0.1 --port 8000
Restart=always

[Install]
WantedBy=multi-user.target
```

```bash
sudo systemctl enable regulatory
sudo systemctl start regulatory
```

### 6. Nginx (Reverse Proxy)

```bash
sudo nano /etc/nginx/sites-available/regulatory
```

```nginx
server {
    listen 80;
    server_name regul.marmec.com.br;

    location / {
        proxy_pass http://127.0.0.1:8000;
        proxy_set_header Host $host;
        proxy_set_header X-Real-IP $remote_addr;
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
    }

    location /pipeline/stream {
        proxy_pass http://127.0.0.1:8000;
        proxy_http_version 1.1;
        proxy_set_header Connection "";
        proxy_set_header Cache-Control no-cache;
        proxy_buffering off;
    }
}
```

```bash
sudo ln -s /etc/nginx/sites-available/regulatory /etc/nginx/sites-enabled/
sudo nginx -t && sudo systemctl reload nginx
```

### 7. SSL (Let's Encrypt)

```bash
sudo apt install certbot python3-certbot-nginx
sudo certbot --nginx -d regul.marmec.com.br
```

---

## Cron Job (Crawl Diário)

```bash
crontab -e
```

```cron
# Re-análise diária de um link às 06:00
0 6 * * * cd /opt/regulatory-pipeline && .venv/bin/python run_pipeline.py https://www.iacs.org.uk/ >> /var/log/regulatory.log 2>&1
```

---

## Monitoramento

### Health Check

```bash
curl http://localhost:8000/health
# {"status":"ok","db":"connected"}
```

### Logs

```bash
# Docker
docker compose logs -f app

# Systemd
journalctl -u regulatory -f

# Arquivo
tail -f /var/log/regulatory.log
```

### Notificações

Notificações são salvas em `data/logs/notifications.jsonl`:

```bash
tail -f data/logs/notifications.jsonl
```

---

## Troubleshooting

### PostgreSQL indisponível
O sistema faz fallback para SQLite automaticamente. Verifique:
```bash
pg_isready -h localhost -p 5432
```

### Playwright erro
```bash
playwright install chromium
playwright install-deps
```

### LLM quota excedida
O LLM Router trata 429 como erro recuperável: retry com backoff exponencial
(`max_retries` e `backoff_base` em `config/llm.yaml`) e, esgotadas as
tentativas, fallback para o próximo provedor da `fallback_chain`. Se a
 cadeia inteira estiver sem cota, o item **permanece na fila** e é
reprocessado depois.

### Diagnóstico de problemas de LLM
1. **Provedores IA** no dashboard: coluna "Última chamada" mostra o resultado,
   a duração e o erro do provedor; botão **Testar** faz conexão individual
   (sem fallback — testa exatamente o provedor escolhido).
2. `GET /pipeline/llm/stats`: chamadas recentes, agregados e histórico de
   fallback (também em `data/logs/llm_calls.jsonl`).
3. Códigos de erro comuns:
   - `ProviderAuthError` → chave inválida/sem permissão (401/403)
   - `ProviderNotFoundError` → modelo inexistente ou endpoint errado (404)
   - `ProviderRateLimitError` → cota/limite atingido (429)
   - `ProviderUnavailableError` → serviço fora do ar (5xx) ou rede
   - `ProviderTimeoutError` → timeout (ajuste `timeout_seconds`)
4. Campos inválidos que a IA não conseguiu corrigir ficam anotados em
   `validation_issues` (no JSON bruto do registro) para revisão humana.

### IMODOCS login falha
1. Verifique credenciais em `config/secrets.env`
2. Teste manualmente no navegador
3. Se o log citar **CAPTCHA (Cloudflare Turnstile)**, salve a sessão manualmente:
   `python scripts/imodocs_login.py` grava `data/imodocs_state.json` e o adapter
   reusa os cookies. Rode de novo quando o log indicar que a sessão expirou.
4. Teste a URL em **Nova Análise** — o IMODOCS é detectado pelo domínio (`docs.imo.org`)
