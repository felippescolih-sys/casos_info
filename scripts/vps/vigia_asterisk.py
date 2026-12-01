#!/usr/bin/env python3
"""Vigia da central do plantão COLIH (Asterisk). Roda na VPS em /usr/local/bin/vigia_asterisk.py.

Por quê (30/11/2026): robôs da internet tentam usar a central sem senha (fraude telefônica) e a
linha do plantão pode cair sem ninguém perceber. Este script SÓ LÊ logs e status, nunca muda a
central, e avisa o responsável por WhatsApp (WAHA, sessão colih). O número de destino fica em
/etc/asterisk/vigia_destino (fora do código, é dado pessoal).

Níveis:
  🔴 urgente  - chamada de fora aceita pela central; tentativa de senha na conta do ATA;
                ATA conectado de endereço fora do Brasil. Avisa na hora (pausa de 30 min por tipo).
  🟡 ataque   - >= LIMITE_HORA tentativas na última hora (só ataque grande; bloqueios do
                fail2ban sozinhos vão para o resumo). No máximo 1 aviso a cada 3 h.
  🟠 fora     - ATA sem responder ou PKNET sem registro em 2 checagens seguidas (~10 min);
                avisa também quando volta.
  🟢 resumo   - todo dia às 8h (Brasília), últimas 24 h.

Uso (cron a cada 5 min, como root):
  vigia_asterisk.py            rodada normal
  vigia_asterisk.py --seco     simula com o fim dos logs, imprime e não envia nem grava estado
  vigia_asterisk.py --teste    envia mensagem de teste com o resumo atual
  vigia_asterisk.py --resumo   envia o resumo agora
"""
import csv
import fcntl
import json
import os
import re
import socket
import subprocess
import sys
import time
import urllib.parse
import urllib.request
from collections import Counter
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

DESTINO_FILE = "/etc/asterisk/vigia_destino"
WAHA_URL = "https://waha.livih.com.br"
SESSAO = "colih"
KEY_FILE = "/etc/asterisk/waha_api_key"

MSG_LOG = "/var/log/asterisk/messages.log"
F2B_LOG = "/var/log/fail2ban.log"
CDR = "/var/log/asterisk/cdr-csv/Master.csv"
ESTADO = "/var/lib/asterisk/vigia_estado.json"
TRAVA = "/run/vigia_asterisk.lock"

LIMITE_HORA = 100  # 01/12/2026: era 30; o ataque de 29-30/11 teve ~33/h no total
PAUSA_ATAQUE = 3 * 3600
PAUSA_URGENTE = 30 * 60
HORA_RESUMO = 8
CHECAGENS_FORA = 2
CONTA_ATA = "ata_fxo"
CONTEXTOS_NORMAIS = {"from-pknet", "from-ata"}  # from-ata = o próprio ATA (autenticado)
URGENTES = ("senha_ata", "ata_ip", "cdr_")

BRT = ZoneInfo("America/Sao_Paulo")
SECO = "--seco" in sys.argv

RE_TS = re.compile(r"^\[([A-Z][a-z]{2} +\d+ \d\d:\d\d:\d\d)\]")
RE_REJ = re.compile(r"Call from '[^']*' \((\d+\.\d+\.\d+\.\d+):\d+\) to extension '([^']*)' rejected")
RE_REG = re.compile(r"Registration from '<?sip:([^@>']*)@[^']*' failed for '(\d+\.\d+\.\d+\.\d+)(?::\d+)?' - (.+)$")
RE_BAN = re.compile(r"^(\d{4}-\d\d-\d\d \d\d:\d\d:\d\d).*\[(asterisk|recidive)\] Ban (\S+)")


def agora():
    return time.time()


def hora_brt(ts=None):
    return datetime.fromtimestamp(ts or agora(), BRT).strftime("%d/%m %H:%M")


def log(msg):
    print(f"{datetime.now(timezone.utc):%F %T} {msg}", flush=True)


# ---------- estado ----------

def carregar_estado():
    try:
        with open(ESTADO) as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return None


def salvar_estado(e):
    if SECO:
        return
    tmp = ESTADO + ".tmp"
    with open(tmp, "w") as f:
        json.dump(e, f)
    os.replace(tmp, ESTADO)


def contar_linhas(p):
    try:
        with open(p, "rb") as f:
            return sum(1 for _ in f)
    except FileNotFoundError:
        return 0


def estado_inicial():
    """Primeira rodada: volta um pedaço dos logs (~últimas horas) para o resumo já ter números;
    na rodada real esse passado é contado mas não gera aviso (ver main)."""
    e = {"arquivos": {}, "cdr_linhas": contar_linhas(CDR), "recentes": [], "horas": {},
         "ultimo": {}, "ata": {"ip": None, "falhas": 0, "alertado": False, "desde": None},
         "pknet": {"falhas": 0, "alertado": False, "desde": None},
         "bans_pendentes": [], "resumo_dia": None, "fila": [], "chat": None}
    for p, recuo in ((MSG_LOG, 2_000_000), (F2B_LOG, 200_000)):
        try:
            st = os.stat(p)
            e["arquivos"][p] = {"ino": st.st_ino, "pos": max(0, st.st_size - recuo)}
        except FileNotFoundError:
            pass
    e["cdr_linhas"] = max(0, e["cdr_linhas"] - 30)
    return e


def ler_novas_linhas(e, p):
    """Linhas novas desde a última rodada; trata rotação/truncamento do arquivo."""
    try:
        st = os.stat(p)
    except FileNotFoundError:
        return []
    info = e["arquivos"].get(p)
    pos = 0 if (not info or info["ino"] != st.st_ino or st.st_size < info["pos"]) else info["pos"]
    with open(p, "rb") as f:
        f.seek(pos)
        dados = f.read()
    fim = dados.rfind(b"\n") + 1  # só linhas completas
    e["arquivos"][p] = {"ino": st.st_ino, "pos": pos + fim}
    return dados[:fim].decode("utf-8", "replace").splitlines()


def balde(e, ts):
    chave = str(int(ts // 3600) * 3600)
    return e["horas"].setdefault(chave, {"n": 0, "ips": {}, "dest": {}, "contas": {},
                                         "bans": 0, "plantao": 0, "urgente": 0})


def somar(d, k, n=1):
    d[k] = d.get(k, 0) + n


# ---------- leitura ----------

def ts_asterisk(txt):
    """Log do Asterisk não tem ano e está em UTC (relógio do servidor)."""
    hoje = datetime.now(timezone.utc)
    dt = datetime.strptime(f"{hoje.year} {' '.join(txt.split())}", "%Y %b %d %H:%M:%S").replace(tzinfo=timezone.utc)
    if dt.timestamp() > hoje.timestamp() + 86400:
        dt = dt.replace(year=hoje.year - 1)
    return dt.timestamp()


def processar_messages(e, urgentes):
    senha_ata = Counter()
    for linha in ler_novas_linhas(e, MSG_LOG):
        m = RE_TS.match(linha)
        if not m:
            continue
        ts = ts_asterisk(m.group(1))
        r = RE_REJ.search(linha)
        g = RE_REG.search(linha)
        if r:
            ip, dest = r.groups()
            b = balde(e, ts)
            b["n"] += 1
            somar(b["ips"], ip)
            somar(b["dest"], dest)
            e["recentes"].append([ts, ip, dest, None])
        elif g:
            conta, ip, _motivo = g.groups()
            b = balde(e, ts)
            b["n"] += 1
            somar(b["ips"], ip)
            somar(b["contas"], conta or "(vazia)")
            e["recentes"].append([ts, ip, None, conta or "(vazia)"])
            if conta == CONTA_ATA:
                senha_ata[ip] += 1
    if senha_ata:
        ips = ", ".join(f"{ip} ({n}x)" for ip, n in senha_ata.most_common(5))
        urgentes.append(("senha_ata",
            "🔴 *Central do plantão: tentativa de senha no ATA*\n"
            f"{sum(senha_ata.values())} tentativa(s) de entrar com a conta do ATA a partir de: {ips}.\n"
            "Se alguém acertar a senha, pode desviar as ligações do plantão. "
            "Se foi você mexendo no ATA, ignore. Se não, vale trocar a senha do ATA."))


def processar_fail2ban(e):
    for linha in ler_novas_linhas(e, F2B_LOG):
        m = RE_BAN.search(linha)
        if m:
            ts = datetime.strptime(m.group(1), "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
            balde(e, ts)["bans"] += 1
            e["bans_pendentes"].append(f"{m.group(3)} ({'1 semana' if m.group(2) == 'recidive' else '24 h'})")


def processar_cdr(e, urgentes):
    try:
        with open(CDR, newline="") as f:
            linhas = list(csv.reader(f))
    except FileNotFoundError:
        return
    if len(linhas) < e["cdr_linhas"]:
        e["cdr_linhas"] = 0
    novas = linhas[e["cdr_linhas"]:]
    e["cdr_linhas"] = len(linhas)
    for c in novas:
        if len(c) < 15:
            continue
        src, dst, ctx, canal, inicio = c[1], c[2], c[3], c[5], c[9]
        try:
            ts = datetime.strptime(inicio, "%Y-%m-%d %H:%M:%S").replace(tzinfo=timezone.utc).timestamp()
        except ValueError:
            ts = agora()
        if ctx == "from-pknet":
            balde(e, ts)["plantao"] += 1
        elif ctx not in CONTEXTOS_NORMAIS:
            balde(e, ts)["urgente"] += 1
            urgentes.append((f"cdr_{ctx}",
                "🔴 *Central do plantão: chamada de fora aceita*\n"
                f"{hora_brt(ts)}: a central aceitou uma chamada que não veio da PKNET "
                f"(contexto {ctx}, ramal {dst or '-'}, origem {src or '-'}, canal {canal}, situação {c[14]}).\n"
                "Isso não deveria acontecer: algum caminho da central ficou aberto. Revise a configuração assim que puder."))


# ---------- status da central ----------

def asterisk_rx(cmd):
    try:
        r = subprocess.run(["asterisk", "-rx", cmd], capture_output=True, text=True, timeout=15)
        return r.stdout if r.returncode == 0 and r.stdout.strip() else None
    except (OSError, subprocess.TimeoutExpired):
        return None


def status_ata():
    out = asterisk_rx(f"sip show peer {CONTA_ATA}")
    if out is None:
        return False, None, "a central (Asterisk) não respondeu"
    ip = re.search(r"Addr->IP\s*:\s*(\d+\.\d+\.\d+\.\d+)", out)
    st = re.search(r"Status\s*:\s*(.+)", out)
    st = st.group(1).strip() if st else "desconhecido"
    return st.startswith("OK"), (ip.group(1) if ip else None), st


def status_pknet():
    out = asterisk_rx("sip show registry")
    if out is None:
        return False, "a central (Asterisk) não respondeu"
    for linha in out.splitlines():
        if "pknettelecom" in linha:
            campos = linha.split()
            estado = campos[4] if len(campos) > 4 else "desconhecido"
            return estado == "Registered", estado
    return False, "registro não encontrado"


def nome_reverso(ip):
    socket.setdefaulttimeout(5)
    try:
        return socket.gethostbyaddr(ip)[0]
    except OSError:
        return None


def checar_fora(e, chave, ok, detalhe, nome, conselho, avisos):
    s = e[chave]
    if ok:
        if s["alertado"]:
            minutos = int((agora() - (s["desde"] or agora())) / 60)
            avisos.append((f"volta_{chave}",
                f"✅ *Plantão de volta: {nome} OK de novo* ({hora_brt()}). Ficou fora cerca de {minutos} min."))
        s.update(falhas=0, alertado=False, desde=None)
        return
    s["falhas"] += 1
    if s["falhas"] == 1:
        s["desde"] = agora()
    if s["falhas"] >= CHECAGENS_FORA and not s["alertado"]:
        s["alertado"] = True
        avisos.append((f"fora_{chave}",
            f"🟠 *Plantão fora do ar: {nome}*\n"
            f"Desde {hora_brt(s['desde'])} ({detalhe}). Ligações para o plantão não estão chegando.\n{conselho}"))


def checar_status(e, urgentes, avisos):
    ok, ip, st = status_ata()
    checar_fora(e, "ata", ok, st, "ATA",
                "Confira se o ATA (HT813) está ligado e com internet.", avisos)
    if ip and ip != e["ata"].get("ip"):
        antigo = e["ata"].get("ip")
        rdns = nome_reverso(ip)
        if antigo and not (rdns or "").endswith(".br"):
            urgentes.append(("ata_ip",
                "🔴 *Central do plantão: ATA conectado de endereço estranho*\n"
                f"A conta do ATA passou a se conectar de {ip} ({rdns or 'sem nome'}), que não parece internet do Brasil. "
                f"Antes era {antigo}.\n"
                "Se o ATA continua na sua casa, alguém pode estar com a senha dele e recebendo as ligações do plantão."))
        e["ata"]["ip"] = ip
    ok, st = status_pknet()
    checar_fora(e, "pknet", ok, f"estado: {st}", "linha da PKNET",
                "Se não voltar em alguns minutos, abra chamado na PKNET.", avisos)


# ---------- mensagens ----------

def top(d, n=3):
    return ", ".join(f"{k} ({v})" for k, v in Counter(d).most_common(n))


def aviso_ataque(e, avisos):
    limite = agora() - 3600
    e["recentes"] = [r for r in e["recentes"] if r[0] >= limite]
    n = len(e["recentes"])
    e["bans_pendentes"] = e["bans_pendentes"][-20:]  # bloqueios só entram no aviso de ataque grande
    if n < LIMITE_HORA:
        return
    if agora() - e["ultimo"].get("ataque", 0) < PAUSA_ATAQUE:
        return
    ips = Counter(r[1] for r in e["recentes"])
    dest = Counter(r[2] for r in e["recentes"] if r[2])
    contas = Counter(r[3] for r in e["recentes"] if r[3])
    partes = ["🟡 *Central do plantão: ataque em andamento*",
              f"Última hora: {n} tentativa(s) de usar a central sem senha, todas recusadas."]
    if ips:
        partes.append(f"Principais origens: {top(ips)}")
    if dest:
        partes.append(f"Para onde tentaram ligar: {top(dest)}")
    if contas:
        partes.append(f"Contas testadas: {top(contas)}")
    if e["bans_pendentes"]:
        partes.append(f"Bloqueados pelo fail2ban: {', '.join(e['bans_pendentes'][:8])}")
    plantao_ok = not e["ata"]["alertado"] and not e["pknet"]["alertado"]
    partes.append("Nada a fazer agora; o plantão segue normal." if plantao_ok
                  else "Atenção: o plantão está com problema (veja o aviso 🟠).")
    partes.append("Se continuar, o próximo aviso deste tipo vem em 3 h.")
    avisos.append(("ataque", "\n".join(partes)))
    e["ultimo"]["ataque"] = agora()
    e["bans_pendentes"] = []


def texto_resumo(e):
    limite = agora() - 86400
    hs = [b for k, b in e["horas"].items() if int(k) >= limite - 3600]
    n = sum(b["n"] for b in hs)
    ips, dest = Counter(), Counter()
    for b in hs:
        ips.update(b["ips"])
        dest.update(b["dest"])
    ok_ata, _, st_ata = status_ata()
    ok_pk, st_pk = status_pknet()
    urg = sum(b["urgente"] for b in hs)
    partes = ["🟢 *Central do plantão: resumo das últimas 24 h*",
              f"Plantão: {'✅' if ok_ata else '❌'} ATA ({st_ata}) · {'✅' if ok_pk else '❌'} linha PKNET ({st_pk})",
              f"Ligações do plantão: {sum(b['plantao'] for b in hs)}"]
    if n:
        partes.append(f"Tentativas de invasão: {n}{'' if urg else ', todas recusadas'} ({len(ips)} endereço(s))")
        partes.append(f"Principais origens: {top(ips)}")
        if dest:
            partes.append(f"Para onde tentaram ligar: {top(dest)}")
    else:
        partes.append("Tentativas de invasão: nenhuma")
    partes.append(f"Bloqueios do fail2ban: {sum(b['bans'] for b in hs)}")
    if urg:
        partes.append(f"⚠️ Chamadas de fora aceitas: {urg} (veja os avisos 🔴)")
    return "\n".join(partes)


def aviso_resumo(e, avisos, forcar=False):
    hoje = datetime.now(BRT)
    if forcar or (hoje.hour == HORA_RESUMO and e.get("resumo_dia") != hoje.strftime("%F")):
        avisos.append(("resumo", texto_resumo(e)))
        e["resumo_dia"] = hoje.strftime("%F")


# ---------- envio ----------

def waha(caminho, corpo=None):
    with open(KEY_FILE) as f:
        chave = f.read().strip()
    req = urllib.request.Request(WAHA_URL + caminho, method="POST" if corpo else "GET",
                                 data=json.dumps(corpo).encode() if corpo else None,
                                 headers={"X-Api-Key": chave, "Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=15) as r:
        return r.status, json.loads(r.read() or b"{}")


def chat_id(e):
    if e.get("chat"):
        return e["chat"]
    with open(DESTINO_FILE) as f:
        destino = re.sub(r"\D", "", f.read())
    numeros = [destino]
    m = re.fullmatch(r"55(\d\d)9(\d{8})", destino)
    if m:
        numeros.append(f"55{m.group(1)}{m.group(2)}")
    for n in numeros:
        _, r = waha(f"/api/contacts/check-exists?session={SESSAO}&phone={urllib.parse.quote(n)}")
        if r.get("numberExists"):
            e["chat"] = r["chatId"]
            return e["chat"]
    raise RuntimeError("número de destino sem WhatsApp")


def enviar(e, avisos):
    """Pausa por tipo nos urgentes; o que falhar fica na fila para a próxima rodada."""
    fila = e.get("fila", [])
    for tipo, texto in avisos:
        if tipo.startswith(URGENTES):
            if agora() - e["ultimo"].get(tipo, 0) < PAUSA_URGENTE:
                continue
            e["ultimo"][tipo] = agora()
        fila.append({"tipo": tipo, "texto": texto, "tent": 0})
    if SECO:
        for item in fila:
            print(f"--- [{item['tipo']}] ---\n{item['texto']}\n")
        e["fila"] = []
        return
    restantes = []
    for item in fila:
        try:
            st, _ = waha("/api/sendText", {"session": SESSAO, "chatId": chat_id(e), "text": item["texto"]})
            log(f"enviado {item['tipo']} http={st}")
        except Exception as erro:  # noqa: BLE001 - qualquer falha de rede vai para a fila
            item["tent"] += 1
            log(f"falha ao enviar {item['tipo']} (tentativa {item['tent']}): {erro}")
            if item["tent"] < 12:
                restantes.append(item)
    e["fila"] = restantes


# ---------- principal ----------

def main():
    trava = open(TRAVA, "w")
    try:
        fcntl.flock(trava, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return
    salvo = None if SECO else carregar_estado()
    primeira = salvo is None
    e = salvo or estado_inicial()
    avisos, urgentes = [], []

    if "--teste" in sys.argv:
        enviar(e, [("teste", "👋 *Teste do vigia da central do plantão*\n"
                    "Daqui para frente você recebe aqui os avisos da central: 🔴 urgente, 🟡 ataque em andamento, "
                    "🟠 plantão fora do ar e 🟢 resumo diário às 8h. Exemplo de resumo:\n\n" + texto_resumo(e))])
        if not primeira:  # sem estado ainda: a primeira rodada normal é que cria (sem avisar o passado)
            salvar_estado(e)
        return
    if "--resumo" in sys.argv:
        aviso_resumo(e, avisos, forcar=True)
        enviar(e, avisos)
        if not primeira:
            salvar_estado(e)
        return

    processar_messages(e, urgentes)
    processar_fail2ban(e)
    processar_cdr(e, urgentes)
    if primeira and not SECO:
        # primeira rodada de verdade: o passado só entra na contagem; registra o ATA e não avisa
        _, e["ata"]["ip"], _ = status_ata()
        urgentes.clear()
        e["bans_pendentes"] = []
        e["ultimo"]["ataque"] = agora()
    else:
        checar_status(e, urgentes, avisos)
    aviso_ataque(e, avisos)
    aviso_resumo(e, avisos)

    corte = agora() - 26 * 3600
    e["horas"] = {k: b for k, b in e["horas"].items() if int(k) >= corte}
    enviar(e, urgentes + avisos)
    salvar_estado(e)


if __name__ == "__main__":
    main()
