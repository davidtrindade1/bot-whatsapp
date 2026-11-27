"""
Bot de WhatsApp para atendimento de um professor de idiomas.

Fluxo:
  WhatsApp (Cloud API da Meta) --webhook--> este servidor --> API do Claude --> resposta no WhatsApp

Comandos que o professor pode mandar do próprio celular (número em OWNER_PHONE)
para o número do bot:
  pausar 5511999999999            -> o bot para de responder esse aluno (você assume)
  retomar 5511999999999           -> o bot volta a responder esse aluno
  responder 5511999999999 texto   -> envia "texto" para o aluno pelo número do bot
  apagar 5511999999999            -> apaga o histórico do aluno (pedido de exclusão de dados)
"""

import hashlib
import hmac
import logging
import os
import re
import sqlite3
import threading
from collections import deque
from datetime import datetime, timedelta, timezone
from pathlib import Path

import anthropic
import requests
from dotenv import load_dotenv
from flask import Flask, abort, request

load_dotenv()

# --- Configuração (vem do arquivo .env) --------------------------------------
def env(name: str, default: str = "") -> str:
    # strip() remove espaços e quebras de linha que às vezes vêm junto ao colar valores
    return os.environ.get(name, default).strip().strip('"').strip("'")


WHATSAPP_TOKEN = env("WHATSAPP_TOKEN")              # token de acesso da Meta
PHONE_NUMBER_ID = env("PHONE_NUMBER_ID")            # ID do número na Meta
VERIFY_TOKEN = env("VERIFY_TOKEN")                  # senha que você inventa para o webhook
APP_SECRET = env("APP_SECRET")                      # "Chave secreta do app" da Meta
OWNER_PHONE = re.sub(r"\D", "", env("OWNER_PHONE"))  # seu celular, só números: 5511999999999
GRAPH_VERSION = env("GRAPH_VERSION", "v21.0")
CLAUDE_MODEL = env("CLAUDE_MODEL", "claude-opus-5-5")
ANTHROPIC_API_KEY = env("ANTHROPIC_API_KEY")

REQUIRED_VARS = {
    "ANTHROPIC_API_KEY": ANTHROPIC_API_KEY,
    "WHATSAPP_TOKEN": WHATSAPP_TOKEN,
    "PHONE_NUMBER_ID": PHONE_NUMBER_ID,
    "VERIFY_TOKEN": VERIFY_TOKEN,
}
MISSING_VARS = [name for name, value in REQUIRED_VARS.items() if not value]
HISTORY_LIMIT = 20  # quantas mensagens anteriores de cada aluno o bot lembra

BASE_DIR = Path(__file__).parent
DB_PATH = BASE_DIR / "conversas.db"
KNOWLEDGE = (BASE_DIR / "conhecimento.md").read_text(encoding="utf-8")
HANDOFF_MARKER = "[[ENCAMINHAR]]"

SYSTEM_PROMPT = f"""Você atende pelo WhatsApp seguindo a base de conhecimento e as instruções abaixo, \
escritas pelo próprio David. Elas definem quem você é, o que pode dizer e quando encaminhar para ele.

<base_de_conhecimento>
{KNOWLEDGE}
</base_de_conhecimento>

Regras técnicas do sistema de mensagens:
- Escreva apenas a mensagem que será enviada ao cliente, em um único bloco de texto.
- Formatação do WhatsApp: *negrito* com um asterisco; não use títulos (#), tabelas nem links em Markdown.
- Use somente as informações da base de conhecimento. O que não estiver nela é desconhecido.
- Responda no idioma em que o cliente escrever. Antes da primeira mensagem do cliente, use o \
país indicado pelo código do telefone (quando informado) para escolher o idioma.
- Quando a conversa precisar ser encaminhada para David (seção "Quando encaminhar para David"), avise o cliente na mensagem \
e termine com uma linha no formato {HANDOFF_MARKER} motivo e resumo do contexto em uma frase \
(esta linha é removida antes do envio e enviada só para David)."""

COUNTRY_CODES = {  # usado para dar uma dica de país/idioma ao bot
    "55": "Brasil", "51": "Peru", "57": "Colômbia", "56": "Chile", "595": "Paraguai",
    "54": "Argentina", "598": "Uruguai", "591": "Bolívia", "52": "México", "34": "Espanha",
}


def country_of(phone: str) -> str | None:
    for code in sorted(COUNTRY_CODES, key=len, reverse=True):
        if phone.startswith(code):
            return COUNTRY_CODES[code]
    return None

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
log = logging.getLogger("bot")

app = Flask(__name__)
claude = anthropic.Anthropic(api_key=ANTHROPIC_API_KEY or "faltando")
if MISSING_VARS:
    log.error("Variáveis faltando no Railway: %s", ", ".join(MISSING_VARS))
db_lock = threading.Lock()
seen_message_ids: set[str] = set()
EVENTS: deque[str] = deque(maxlen=30)  # últimos acontecimentos, exibidos em /diagnostico


def event(msg: str) -> None:
    """Registra um acontecimento (sem conteúdo de mensagens) para a página de diagnóstico."""
    hora = datetime.now(timezone(timedelta(hours=-3))).strftime("%d/%m %H:%M:%S")
    EVENTS.append(f"{hora} — {msg}")


# --- Banco de dados (histórico e pausas) -------------------------------------
def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB_PATH)
    conn.execute(
        "CREATE TABLE IF NOT EXISTS mensagens ("
        " id INTEGER PRIMARY KEY AUTOINCREMENT, telefone TEXT, papel TEXT, texto TEXT,"
        " criado_em TIMESTAMP DEFAULT CURRENT_TIMESTAMP)"
    )
    conn.execute("CREATE TABLE IF NOT EXISTS pausados (telefone TEXT PRIMARY KEY)")
    return conn


def save_message(phone: str, role: str, text: str) -> None:
    with db_lock, db() as conn:
        conn.execute(
            "INSERT INTO mensagens (telefone, papel, texto) VALUES (?, ?, ?)",
            (phone, role, text),
        )


def load_history(phone: str) -> list[dict]:
    with db_lock, db() as conn:
        rows = conn.execute(
            "SELECT papel, texto FROM mensagens WHERE telefone = ? ORDER BY id DESC LIMIT ?",
            (phone, HISTORY_LIMIT),
        ).fetchall()
    history = [{"role": r, "content": t} for r, t in reversed(rows)]
    while history and history[0]["role"] != "user":  # a conversa precisa começar pelo aluno
        history.pop(0)
    return history


def delete_history(phone: str) -> None:
    with db_lock, db() as conn:
        conn.execute("DELETE FROM mensagens WHERE telefone = ?", (phone,))
        conn.execute("DELETE FROM pausados WHERE telefone = ?", (phone,))


def set_paused(phone: str, paused: bool) -> None:
    with db_lock, db() as conn:
        if paused:
            conn.execute("INSERT OR IGNORE INTO pausados VALUES (?)", (phone,))
        else:
            conn.execute("DELETE FROM pausados WHERE telefone = ?", (phone,))


def is_paused(phone: str) -> bool:
    with db_lock, db() as conn:
        return conn.execute("SELECT 1 FROM pausados WHERE telefone = ?", (phone,)).fetchone() is not None


# --- WhatsApp ----------------------------------------------------------------
def send_whatsapp(to: str, text: str) -> bool:
    resp = requests.post(
        f"https://graph.facebook.com/{GRAPH_VERSION}/{PHONE_NUMBER_ID}/messages",
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        json={"messaging_product": "whatsapp", "to": to, "type": "text", "text": {"body": text}},
        timeout=30,
    )
    if resp.status_code >= 400:
        log.error("Erro ao enviar para %s: %s %s", to, resp.status_code, resp.text)
        try:
            detail = resp.json().get("error", {}).get("message", "")
        except ValueError:
            detail = resp.text[:150]
        event(f"❌ Falha ao enviar para {to}: HTTP {resp.status_code} {detail[:200]}")
        return False
    log.info("Mensagem enviada para %s", to)
    event(f"✅ Mensagem enviada para {to}")
    return True


def notify_owner(text: str) -> None:
    if OWNER_PHONE:
        send_whatsapp(OWNER_PHONE, text)


# --- Claude ------------------------------------------------------------------
def ask_claude(history: list[dict], phone: str) -> str:
    country = country_of(phone)
    messages = list(history)
    if country:
        # Mensagem de sistema no fim da conversa: informa o país sem alterar o histórico salvo.
        messages.append({"role": "system", "content": f"Código do telefone do cliente: {country} (a nacionalidade pode ser outra)."})
    params = dict(
        model=CLAUDE_MODEL,
        max_tokens=2000,
        system=[{"type": "text", "text": SYSTEM_PROMPT, "cache_control": {"type": "ephemeral"}}],
        messages=messages,
        output_config={"effort": "low"},  # conversa simples: respostas rápidas e baratas
    )
    try:
        # Se o modelo principal recusar por engano, a API tenta outro modelo automaticamente.
        response = claude.beta.messages.create(
            **params, betas=["server-side-fallback-2026-07-01"], fallbacks="default"
        )
    except anthropic.BadRequestError as e:
        log.warning("Claude recusou os parâmetros extras (%s); tentando chamada simples", e.message)
        response = claude.messages.create(**params)
    log.info("Claude respondeu (stop_reason=%s)", response.stop_reason)
    event(f"🤖 Claude respondeu (stop_reason={response.stop_reason})")
    if response.stop_reason == "refusal":
        return f"Vou passar sua mensagem para o David, tudo bem? 🙂\n{HANDOFF_MARKER} a assistente não conseguiu responder automaticamente."
    return "".join(b.text for b in response.content if b.type == "text").strip()


# --- Lógica principal --------------------------------------------------------
def handle_owner_command(text: str) -> bool:
    """Trata comandos do professor. Retorna True se era um comando."""
    m = re.match(r"^\s*(pausar|retomar|responder|apagar)\s+\+?(\d{10,15})\s*(.*)$", text, re.I | re.S)
    if not m:
        return False
    command, phone, rest = m.group(1).lower(), m.group(2), m.group(3).strip()
    if command == "pausar":
        set_paused(phone, True)
        notify_owner(f"✅ Bot pausado para {phone}. Use: responder {phone} <mensagem>")
    elif command == "retomar":
        set_paused(phone, False)
        notify_owner(f"✅ Bot voltou a responder {phone}.")
    elif command == "apagar":
        delete_history(phone)
        notify_owner(f"🗑️ Histórico de {phone} apagado.")
    elif rest:
        send_whatsapp(phone, rest)
        save_message(phone, "assistant", rest)
        notify_owner(f"✅ Enviado para {phone}.")
    return True


def handle_message(phone: str, name: str, msg: dict) -> None:
    try:
        if msg.get("type") != "text":
            if not is_paused(phone):
                send_whatsapp(phone, "Por enquanto só consigo ler mensagens de texto 🙂 Pode me escrever?")
            return

        text = msg["text"]["body"]

        if OWNER_PHONE and phone == OWNER_PHONE:
            if not handle_owner_command(text):
                notify_owner(
                    "Comandos:\n"
                    "• pausar 5511999999999\n"
                    "• retomar 5511999999999\n"
                    "• responder 5511999999999 sua mensagem\n"
                    "• apagar 5511999999999 (exclui o histórico do aluno)"
                )
            return

        save_message(phone, "user", text)

        if is_paused(phone):
            notify_owner(f"💬 {name} ({phone}) [bot pausado]:\n{text}")
            return

        reply = ask_claude(load_history(phone), phone)
        reply, _, reason = reply.partition(HANDOFF_MARKER)
        reply, reason = reply.strip(), reason.strip()
        needs_human = bool(_)

        if reply:
            send_whatsapp(phone, reply)
            save_message(phone, "assistant", reply)

        if needs_human:
            country = country_of(phone) or "país desconhecido"
            notify_owner(
                f"🔔 {name} ({phone}, {country}) precisa de você.\n"
                f"Motivo: {reason or 'não informado'}\n"
                f"Última mensagem: {text}\n\n"
                f"Para assumir: pausar {phone}\n"
                f"Para responder: responder {phone} <mensagem>"
            )
    except Exception as e:
        handle_failure(phone, name, e)


FALLBACK_REPLY = {
    "pt": "Olá! Recebi sua mensagem 😊 O David vai te responder em breve.",
    "es": "¡Hola! Recibí tu mensaje 😊 David te responderá pronto.",
}


def handle_failure(phone: str, name: str, error: Exception) -> None:
    """Quando a IA falha: avisa o cliente com uma mensagem padrão e registra o erro."""
    lang = "pt" if (country_of(phone) or "Brasil") == "Brasil" else "es"
    send_whatsapp(phone, FALLBACK_REPLY[lang])
    log.error("Falha ao responder %s", phone, exc_info=error)
    if isinstance(error, anthropic.AuthenticationError):
        problem = "a chave do Claude (ANTHROPIC_API_KEY) no Railway é inválida"
    elif isinstance(error, anthropic.APIStatusError):
        problem = f"erro na API do Claude: {error.status_code} {error.message[:200]}"
    else:
        problem = f"{type(error).__name__}: {str(error)[:200]}"
    event(f"❌ Não consegui responder {phone}: {problem}")
    notify_owner(f"⚠️ {name} ({phone}) recebeu a resposta padrão porque {problem}.")


def valid_signature(raw_body: bytes, header: str | None) -> bool:
    if not APP_SECRET:
        return True  # sem APP_SECRET configurado, não verifica (não recomendado em produção)
    expected = "sha256=" + hmac.new(APP_SECRET.encode(), raw_body, hashlib.sha256).hexdigest()
    return hmac.compare_digest(expected, header or "")


# --- Rotas -------------------------------------------------------------------
@app.get("/webhook")
def verify():
    """A Meta chama isto uma vez para confirmar que o webhook é seu."""
    token = request.args.get("hub.verify_token", "").strip()
    if request.args.get("hub.mode") == "subscribe" and VERIFY_TOKEN and token == VERIFY_TOKEN:
        return request.args.get("hub.challenge", ""), 200
    abort(403)


@app.post("/webhook")
def receive():
    if not valid_signature(request.get_data(), request.headers.get("X-Hub-Signature-256")):
        log.warning("Webhook recusado: assinatura inválida (confira APP_SECRET no Railway)")
        event("❌ Webhook recusado: assinatura inválida — a APP_SECRET no Railway não confere com a do app")
        abort(403)

    data = request.get_json(silent=True) or {}
    values = [c.get("value", {}) for e in data.get("entry", []) for c in e.get("changes", [])]
    log.info(
        "Webhook recebido: %d mensagem(ns), %d status",
        sum(len(v.get("messages", [])) for v in values),
        sum(len(v.get("statuses", [])) for v in values),
    )
    for v in values:
        for m in v.get("messages", []):
            event(f"📩 Mensagem recebida de {m.get('from')} (tipo {m.get('type')})")
        for s in v.get("statuses", []):
            erro = "; ".join(e.get("title", "") + " " + e.get("message", "") for e in s.get("errors", []))
            if s.get("status") == "failed":
                event(f"❌ Meta informou falha na entrega para {s.get('recipient_id')}: {erro[:200]}")
    for entry in data.get("entry", []):
        for change in entry.get("changes", []):
            value = change.get("value", {})
            names = {c["wa_id"]: c.get("profile", {}).get("name", "") for c in value.get("contacts", [])}
            for msg in value.get("messages", []):
                if msg["id"] in seen_message_ids:  # a Meta às vezes reenvia a mesma mensagem
                    continue
                seen_message_ids.add(msg["id"])
                phone = msg["from"]
                # Responde 200 na hora e processa em segundo plano (senão a Meta reenvia).
                threading.Thread(
                    target=handle_message, args=(phone, names.get(phone, phone), msg), daemon=True
                ).start()
    return "ok", 200


@app.get("/")
def health():
    if MISSING_VARS:
        return "⚠️ Bot no ar, mas faltam estas variáveis no Railway: " + ", ".join(MISSING_VARS), 200
    avisos = []
    if not APP_SECRET:
        avisos.append("APP_SECRET não configurado (recomendado)")
    if not OWNER_PHONE:
        avisos.append("OWNER_PHONE não configurado (você não receberá avisos)")
    return "Bot do WhatsApp no ar ✅" + ("<br>" + "<br>".join(avisos) if avisos else ""), 200


def graph(method: str, path: str, **params) -> tuple[int, dict]:
    """Chamada à API da Meta com o token do bot. Retorna (status HTTP, resposta em JSON)."""
    resp = requests.request(
        method,
        f"https://graph.facebook.com/{GRAPH_VERSION}/{path}",
        headers={"Authorization": f"Bearer {WHATSAPP_TOKEN}"},
        params=params,
        timeout=30,
    )
    try:
        return resp.status_code, resp.json()
    except ValueError:
        return resp.status_code, {"texto": resp.text[:300]}


def graph_error(body: dict) -> str:
    err = body.get("error", {})
    return f'{err.get("message", body)} (código {err.get("code", "?")})'


@app.get("/diagnostico")
def diagnostics():
    """Verifica a ligação com a Meta. Uso: /diagnostico?senha=SEU_VERIFY_TOKEN (&assinar=1 para corrigir)."""
    if not VERIFY_TOKEN or request.args.get("senha", "").strip() != VERIFY_TOKEN:
        abort(403)
    lines: list[str] = []

    def ok(msg): lines.append(f"✅ {msg}")
    def bad(msg): lines.append(f"❌ {msg}")
    def info(msg): lines.append(f"ℹ️ {msg}")

    if MISSING_VARS:
        bad("Variáveis faltando: " + ", ".join(MISSING_VARS))

    # 0. A chave do Claude funciona? (listar modelos não gasta créditos)
    try:
        claude.models.retrieve(CLAUDE_MODEL)
        ok(f"Chave do Claude válida (modelo {CLAUDE_MODEL} disponível)")
    except anthropic.AuthenticationError:
        bad("Chave do Claude INVÁLIDA: confira a ANTHROPIC_API_KEY no Railway")
    except anthropic.APIStatusError as e:
        bad(f"Chave do Claude: erro {e.status_code} {e.message[:200]}")
    except Exception as e:
        bad(f"Não foi possível testar a chave do Claude: {type(e).__name__}")

    # 1. O token consegue ver o número?
    status, body = graph("GET", PHONE_NUMBER_ID, fields="display_phone_number,verified_name,status,platform_type")
    if status == 200:
        ok(f'Número {body.get("display_phone_number")} ({body.get("verified_name")}): '
           f'status {body.get("status")}, plataforma {body.get("platform_type")}')
    else:
        bad(f"O token não consegue acessar o PHONE_NUMBER_ID: {graph_error(body)}")

    # 2. Quais contas do WhatsApp (WABA) o token alcança?
    status, body = graph("GET", "debug_token", input_token=WHATSAPP_TOKEN)
    wabas: list[str] = []
    my_app_id, my_app_name = "", "seu app"
    if status == 200:
        data = body.get("data", {})
        my_app_id = str(data.get("app_id", ""))
        my_app_name = data.get("application") or my_app_name
        expires = data.get("expires_at", 0)
        if data.get("is_valid"):
            ok("Token válido" + (" e sem prazo de validade" if not expires else " (ATENÇÃO: este token expira)"))
        else:
            bad("O token está inválido ou expirado. Gere um novo token permanente.")
        scopes = {s.get("scope"): s.get("target_ids", []) for s in data.get("granular_scopes", [])}
        for needed in ("whatsapp_business_messaging", "whatsapp_business_management"):
            (ok if needed in scopes else bad)(f"Permissão {needed}")
        wabas = list(scopes.get("whatsapp_business_management", []))
    else:
        bad(f"Não foi possível analisar o token: {graph_error(body)}")

    # Conta informada manualmente (?waba=ID ou variável WABA_ID) ou descoberta pelas empresas do token
    for extra in (request.args.get("waba", ""), env("WABA_ID")):
        if extra.strip().isdigit() and extra.strip() not in wabas:
            wabas.append(extra.strip())
    if not wabas:
        status, body = graph("GET", "me/businesses", fields="id")
        for biz in body.get("data", []) if status == 200 else []:
            for edge in ("owned_whatsapp_business_accounts", "client_whatsapp_business_accounts"):
                s, b2 = graph("GET", f'{biz["id"]}/{edge}', fields="id")
                wabas += [w["id"] for w in b2.get("data", []) if s == 200 and w["id"] not in wabas]
    if not wabas:
        bad("Não encontrei a conta do WhatsApp Business. Atribua a conta do WhatsApp ao usuário do sistema "
            "(Controle total) ou informe o ID dela no endereço: &waba=ID_DA_CONTA")

    # 3. Cada conta tem o número? O app está inscrito para receber as mensagens?
    for waba in wabas:
        status, body = graph("GET", f"{waba}/phone_numbers", fields="id,display_phone_number")
        numbers = [n.get("id") for n in body.get("data", [])] if status == 200 else []
        if PHONE_NUMBER_ID not in numbers:
            info(f"Conta {waba}: não contém o seu número (ignorada)")
            continue
        ok(f"Conta do WhatsApp {waba} contém o seu número")
        if request.args.get("assinar") == "1":
            status, body = graph("POST", f"{waba}/subscribed_apps")
            (ok if status == 200 and body.get("success") else bad)(
                "App inscrito na conta agora" if status == 200 else f"Falha ao inscrever: {graph_error(body)}")
        status, body = graph("GET", f"{waba}/subscribed_apps")
        apps = [a.get("whatsapp_business_api_data", {}) for a in body.get("data", [])]
        names = ", ".join(a.get("name", "?") for a in apps) or "nenhum"
        if my_app_id and any(str(a.get("id")) == my_app_id for a in apps):
            ok(f"O seu app ({my_app_name}) está inscrito e recebe as mensagens. Inscritos: {names}")
        else:
            bad(f"O seu app ({my_app_name}) NÃO está inscrito nesta conta, por isso as mensagens não "
                f"chegam ao bot. Inscritos hoje: {names}. "
                f'<a href="?senha={VERIFY_TOKEN}&waba={waba}&assinar=1">Clique aqui para inscrever o seu app</a>')

    lines.append("<h3>Últimos acontecimentos (desde o último reinício)</h3>")
    lines += list(reversed(EVENTS)) or ["Nenhum ainda: nenhuma mensagem chegou ao bot desde o último reinício."]
    page = "<br>".join(lines)
    return (f'<meta charset="utf-8"><meta name="viewport" content="width=device-width">'
            f'<div style="font:16px/1.7 system-ui;padding:16px;max-width:760px">'
            f"<h2>Diagnóstico do bot</h2>{page}</div>"), 200


@app.get("/privacidade")
def privacy_policy():
    """Política de privacidade pública (a Meta exige o link para publicar o app)."""
    html = (BASE_DIR / "privacidade.html").read_text(encoding="utf-8")
    email = env("CONTACT_EMAIL")  # opcional: e-mail de contato exibido na página
    html = html.replace("{{CONTATO_EMAIL}}", f" ou pelo e-mail {email}" if email else "")
    html = html.replace("{{CONTATO_EMAIL_EXCLUSAO}}", f", ou escreva para {email}" if email else "")
    return html, 200, {"Content-Type": "text/html; charset=utf-8"}


if __name__ == "__main__":
    app.run(host="0.0.0.0", port=int(os.environ.get("PORT", 8000)))
