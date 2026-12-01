# BusSP

Ônibus de São Paulo em tempo real. Mapa com ônibus perto de você, busca de linhas e previsão de chegada nas paradas. Instalável no celular (PWA).

Sem token da SPTrans ele roda em **modo demonstração** (dados fictícios), só para você testar a interface.

## Publicar pelo celular (grátis)

### 1. Colocar no GitHub
1. No navegador do celular, abra github.com e crie um repositório novo (ex.: `bussp`).
2. Clique em **Add file > Upload files** e envie `main.py` e `requirements.txt`. Depois **Commit changes**.

### 2. Publicar no Render
1. Em render.com, faça login com o GitHub e escolha **New > Web Service**.
2. Selecione o repositório `bussp`.
3. Configure:
   - **Runtime:** Python
   - **Build Command:** `pip install -r requirements.txt`
   - **Start Command:** `uvicorn main:app --host 0.0.0.0 --port $PORT`
   - **Instance Type:** Free
4. Clique em **Create Web Service**. Em alguns minutos você ganha um endereço `https://bussp-xxxx.onrender.com`.
5. Abra no celular. Vai aparecer a faixa laranja de modo demonstração.

Obs.: no plano grátis do Render o app "dorme" após um tempo sem uso e a primeira abertura demora ~30 a 60 segundos.

### 3. Ativar dados reais (token da SPTrans, grátis)
1. Crie uma conta em https://www.sptrans.com.br/desenvolvedores/ e cadastre um aplicativo para receber o **token** da API Olho Vivo.
2. No Render, abra o serviço > **Environment** > **Add Environment Variable**:
   - Key: `SPTRANS_TOKEN`
   - Value: o token que você recebeu
3. Salve. O Render reinicia sozinho e a faixa laranja some.

### 4. Instalar como app
- **Android (Chrome):** menu ⋮ > *Adicionar à tela inicial* / *Instalar app*
- **iPhone (Safari):** botão compartilhar > *Adicionar à Tela de Início*

## O que já funciona
- Ônibus num raio de 1 km da sua posição, atualizando a cada 15 s
- Busca de linha (ex.: `8000`) e mapa com todos os ônibus daquela linha
- Busca de parada e previsão de chegada das próximas linhas

## Próximos passos
- Rota de A para B (ônibus + metrô + a pé)
- Alertas de atraso e greve
- Lotação e problemas reportados pelos usuários
- Paradas próximas pela localização
