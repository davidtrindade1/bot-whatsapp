# Bot de WhatsApp: atendente virtual do professor

O bot responde automaticamente às mensagens no WhatsApp usando o Claude e só fala o que está
em `conhecimento.md` (preços, serviços, horários). Quando não sabe a resposta, ou quando o aluno
quer se matricular, pagar ou falar com você, ele avisa no seu celular pessoal.

## Arquivos
| Arquivo | Para que serve |
|---|---|
| `conhecimento.md` | **Suas informações.** É o único arquivo que você vai editar no dia a dia. |
| `app.py` | O código do bot. |
| `.env.example` | Modelo das senhas e chaves. Copie para `.env` e preencha. |
| `requirements.txt`, `Procfile` | Arquivos que a hospedagem usa para instalar e iniciar o bot. |

## Comandos que você manda do seu celular pessoal para o número do bot
- `pausar 5521988887777`: o bot para de responder esse aluno e você assume a conversa
- `responder 5521988887777 Oi, aqui é o professor!`: envia a mensagem pelo número do bot
- `retomar 5521988887777`: o bot volta a atender esse aluno
- `apagar 5521988887777`: apaga o histórico do aluno (use quando alguém pedir a exclusão dos dados)

Enquanto um aluno estiver pausado, as mensagens dele são encaminhadas para você.

---

## Passo a passo da instalação

### 1. Chave da API do Claude
1. Crie uma conta em **platform.claude.com** e adicione créditos (cobrança por uso).
2. Vá em **API Keys** → **Create Key** e guarde a chave (começa com `sk-ant-`).

### 2. WhatsApp Business Platform (Meta)
1. Acesse **business.facebook.com** e crie (ou use) seu portfólio empresarial.
2. Em **developers.facebook.com** → **Meus apps** → **Criar app** → tipo **Empresa** → adicione o produto **WhatsApp**.
3. Em **WhatsApp → Configuração da API**:
   - anote o **Phone number ID** (ID do número de telefone);
   - adicione seu número comercial real (ele recebe um código por SMS ou ligação).
4. Crie um **token permanente**: Configurações do negócio → **Usuários do sistema** → crie um usuário
   administrador → **Gerar token** com as permissões `whatsapp_business_messaging` e
   `whatsapp_business_management`. O token temporário da tela inicial expira em 24h.
5. Em **Configurações do app → Básico**, copie a **Chave secreta do app** (`APP_SECRET`).

> ⚠️ **Sobre o seu número atual:** um número ligado à API normalmente deixa de funcionar no app
> WhatsApp Business do celular. A Meta oferece em alguns casos a "coexistência" (usar o app e a API
> no mesmo número), então confira se ela está disponível para você durante o cadastro. Se não
> estiver, considere usar um número novo só para o bot.

### 3. Hospedar o bot (exemplo com o Railway)
1. Crie uma conta no **GitHub** e envie esta pasta para um repositório **privado**.
2. Em **railway.com** → **New Project** → **Deploy from GitHub repo** → escolha o repositório.
3. Em **Variables**, cadastre as variáveis do `.env.example` com os seus valores.
4. Em **Settings → Networking → Generate Domain** você recebe um endereço como
   `https://seu-bot.up.railway.app`.
5. Abra esse endereço: se aparecer "Bot do WhatsApp no ar ✅", está funcionando.

> O histórico das conversas fica no arquivo `conversas.db`. Em hospedagens sem disco persistente,
> ele é apagado quando o bot reinicia. Para manter o histórico, adicione um *Volume* no Railway
> montado na pasta do app.

### 4. Ligar o webhook (avisa o bot quando chega mensagem)
1. Em developers.facebook.com → seu app → **WhatsApp → Configuração**, na seção **Webhook**:
   - **URL de callback:** `https://seu-bot.up.railway.app/webhook`
   - **Token de verificação:** o mesmo valor de `VERIFY_TOKEN`
2. Clique em **Verificar e salvar** e assine o campo **messages**.

### 5. Testar
1. Do seu celular pessoal, mande "oi" para o número do bot: ele deve te mostrar a lista de comandos.
2. De outro número, pergunte "quanto custa o clube de espanhol?".

---

## ⚠️ Regra das 24 horas do WhatsApp
O WhatsApp só deixa uma empresa enviar mensagens livres para quem escreveu para ela nas
**últimas 24 horas**. Na prática:
- o bot sempre consegue responder os alunos, porque eles acabaram de escrever;
- os **avisos para você** só chegam se você tiver mandado alguma mensagem para o número do bot
  nas últimas 24h. Mande um "oi" de manhã, por exemplo. Fora dessa janela, a solução é criar um
  *modelo de mensagem* aprovado pela Meta, que dá para adicionar depois.

## Custos aproximados
- **Claude:** cobrado por uso. O modelo padrão é o `claude-opus-5-5`. Para gastar menos, defina
  `CLAUDE_MODEL=claude-haiku-5-5` nas variáveis: é bem mais barato e dá conta de perguntas simples.
- **Meta:** respostas a mensagens dos clientes (janela de atendimento) costumam ser gratuitas;
  mensagens iniciadas pela empresa com modelos são pagas. Confira a tabela atual da Meta.
- **Hospedagem:** o Railway cobra poucos dólares por mês para um bot pequeno.

## Testar no seu computador (opcional)
```bash
python3 -m venv .venv && source .venv/bin/activate
pip install -r requirements.txt
cp .env.example .env   # e preencha
python app.py
```
Para a Meta alcançar seu computador, use um túnel como o `ngrok http 8000`.
