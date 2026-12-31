import os
import re
import random
import json
import asyncio
import atexit
from threading import Thread
from http.server import HTTPServer, BaseHTTPRequestHandler
import discord
from discord.ext import commands
import psycopg2
from urllib.parse import urlparse

# --- SERVIDOR WEB PARA O RENDER (MANTÉM O APP VIVO) ---
class HealthCheckHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        self.send_response(200)
        self.end_headers()
        self.wfile.write(b"Bot Roipau esta rodando com Banco na Nuvem!")

    def do_HEAD(self):
        self.do_GET()

def run_web_server():
    port = int(os.environ.get("PORT", 8080))
    server = HTTPServer(('0.0.0.0', port), HealthCheckHandler)
    print(f"🌐 Servidor web rodando na porta {port}")
    server.serve_forever()

Thread(target=run_web_server, daemon=False).start()

# --- CONFIGURAÇÃO DO BANCO DE DADOS POSTGRESQL (NUVEM) ---
DATABASE_URL = os.environ.get("DATABASE_URL")

def conectar_db():
    if not DATABASE_URL:
        return None
    try:
        url = urlparse(DATABASE_URL)
        return psycopg2.connect(
            database=url.path.lstrip("/"),
            user=url.username,
            password=url.password,
            host=url.hostname,
            port=url.port or 5432,
            connect_timeout=8,
            sslmode="require"
        )
    except Exception as e:
        print(f"⚠️ Erro ao conectar no PostgreSQL: {e}")
        return None

def inicializar_tabelas():
    conn = conectar_db()
    if not conn:
        print("⚠️ Aviso: DATABASE_URL não configurada ou sem conexão!")
        return
    try:
        cur = conn.cursor()
        cur.execute("""
            CREATE TABLE IF NOT EXISTS dados_bot (
                chave VARCHAR(50) PRIMARY KEY,
                conteudo TEXT
            );
        """)
        conn.commit()
        cur.close()
        conn.close()
        print("✅ Tabelas do banco de dados na nuvem inicializadas com sucesso!")
    except Exception as e:
        print(f"⚠️ Erro ao inicializar tabelas no banco: {e}")

inicializar_tabelas()

def carregar_do_db(chave, padrao):
    conn = conectar_db()
    if not conn:
        return padrao
    try:
        cur = conn.cursor()
        cur.execute("SELECT conteudo FROM dados_bot WHERE chave = %s;", (chave,))
        res = cur.fetchone()
        cur.close()
        conn.close()
        if res:
            return json.loads(res[0])
    except Exception as e:
        print(f"⚠️ Erro ao carregar {chave} do banco: {e}")
    return padrao

def salvar_no_db(chave, dados):
    conn = conectar_db()
    if not conn:
        return
    try:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO dados_bot (chave, conteudo) VALUES (%s, %s)
            ON CONFLICT (chave) DO UPDATE SET conteudo = EXCLUDED.conteudo;
        """, (chave, json.dumps(dados, ensure_ascii=False)))
        conn.commit()
        cur.close()
        conn.close()
    except Exception as e:
        print(f"⚠️ Erro ao salvar {chave} no banco: {e}")

def carregar_dados_iniciais():
    try:
        raw_listas = carregar_do_db("listas_ativas", {})
        return {int(k) if str(k).isdigit() else k: v for k, v in raw_listas.items()}
    except Exception:
        return {}

def normalizar_estrutura_estats(dados):
    if not isinstance(dados, dict):
        dados = {}
    jogadores = dados.get("jogadores")
    if not isinstance(jogadores, dict):
        jogadores = {}
    partidas = dados.get("partidas")
    if not isinstance(partidas, list):
        partidas = []
    partidas_totais = int(dados.get("partidas_totais", 0) or 0)
    if partidas and partidas_totais < len(partidas):
        partidas_totais = len(partidas)
    return {
        "jogadores": jogadores,
        "partidas": partidas,
        "partidas_totais": partidas_totais
    }

listas_ativas = carregar_dados_iniciais()
estatisticas_cla = normalizar_estrutura_estats(
    carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
)
_lock_listas = asyncio.Lock()

# --- FILA / FLUSH EM SEGUNDO PLANO (WRITE-BEHIND) ---
INTERVALO_FLUSH_LISTAS = 5.0  # segundos para agrupar cliques após salvar a lista
_listas_dirty = False
_flush_task = None

def _serializar_listas_ativas():
    serializavel = {}
    for k, v in listas_ativas.items():
        if isinstance(v, dict):
            copia = {dk: dv for dk, dv in v.items() if dk != "view"}
            serializavel[str(k)] = copia
        else:
            serializavel[str(k)] = v
    return serializavel

def salvar_listas_imediato():
    global _listas_dirty
    salvar_no_db("listas_ativas", _serializar_listas_ativas())
    _listas_dirty = False

async def _flush_listas_apos_delay():
    global _listas_dirty, _flush_task
    try:
        await asyncio.sleep(INTERVALO_FLUSH_LISTAS)
        async with _lock_listas:
            if _listas_dirty:
                payload = _serializar_listas_ativas()
                await asyncio.to_thread(salvar_no_db, "listas_ativas", payload)
                _listas_dirty = False
    except asyncio.CancelledError:
        pass
    except Exception as e:
        print(f"⚠️ Erro no flush em segundo plano de listas_ativas: {e}")
    finally:
        _flush_task = None

def agendar_salvar_listas():
    """Marca as listas como alteradas e agenda upload agrupado em segundo plano."""
    global _listas_dirty, _flush_task
    _listas_dirty = True
    try:
        loop = asyncio.get_running_loop()
        if _flush_task is None or _flush_task.done():
            _flush_task = loop.create_task(_flush_listas_apos_delay())
    except RuntimeError:
        salvar_listas_imediato()

async def flush_listas_agora(forcar=True):
    """Força envio imediato ao Supabase (usar em comandos críticos)."""
    global _listas_dirty, _flush_task
    if _flush_task and not _flush_task.done():
        _flush_task.cancel()
        _flush_task = None
    if forcar or _listas_dirty:
        payload = _serializar_listas_ativas()
        await asyncio.to_thread(salvar_no_db, "listas_ativas", payload)
        _listas_dirty = False

def salvar_listas():
    """Mantém compatibilidade: agenda o salvamento em segundo plano."""
    agendar_salvar_listas()

def salvar_estats():
    global estatisticas_cla
    estatisticas_cla = normalizar_estrutura_estats(estatisticas_cla)
    salvar_no_db("estatisticas_cla", estatisticas_cla)

@atexit.register
def _flush_ao_sair():
    if _listas_dirty:
        try:
            salvar_listas_imediato()
        except Exception:
            pass

async def responder_efemero_seguro(interaction: discord.Interaction, mensagem: str):
    try:
        if not interaction.response.is_done():
            await interaction.response.send_message(mensagem, ephemeral=True)
        else:
            await interaction.followup.send(mensagem, ephemeral=True)
    except discord.NotFound:
        pass
    except Exception as e:
        print(f"⚠️ Erro ao enviar resposta efêmera: {e}")

# --- CONFIGURAÇÃO DO BOT DISCORD ---
intents = discord.Intents.default()
intents.message_content = True
intents.reactions = True

bot = commands.Bot(command_prefix="!", intents=intents)

# --- IDs DOS CANAIS OFICIAIS ---
CANAL_AVISO_ID = 1570420721312866436
CANAL_ESCALACAO_ID = 1570429628588499086
CANAL_DADOS_FECHADO_ID = 1572265046002638878
CANAL_RESULTADOS_ID = 1572265122066604212
CANAL_MELHORES_SEMANA_ID = 1572363417606430861

VERSAO_ATUAL = "v5.11-CreateSync-5sBatch"
ARQUIVO_VERSAO = "ultima_versao.txt"

ORDEM_CATEGORIAS_MELHORES = ["GOLEIRO", "ZAGUEIRO", "VOLANTE", "MEIA", "ATAQUE"]
ROTULOS_MELHOR = {
    "GOLEIRO": "🧤 Melhor Goleiro",
    "ZAGUEIRO": "🛡️ Melhor Zagueiro",
    "VOLANTE": "🧱 Melhor Volante",
    "MEIA": "⚙️ Melhor Meia",
    "ATAQUE": "🎯 Melhor Atacante",
}

async def obter_canal(canal_id):
    canal = bot.get_channel(canal_id)
    if canal:
        return canal
    try:
        return await bot.fetch_channel(canal_id)
    except Exception as e:
        print(f"⚠️ Não foi possível obter o canal {canal_id}: {e}")
        return None

def categoria_da_posicao(pos):
    pos = str(pos or "").upper().strip()
    if pos in ["ATD", "ATE", "ATA"]:
        return "ATAQUE"
    if pos in ["GL", "GOL"]:
        return "GOLEIRO"
    if pos in ["VOL", "VLD", "VLE"]:
        return "VOLANTE"
    if pos in ["ZAG", "ZGE", "ZGD", "LAT", "LE", "LD"]:
        return "ZAGUEIRO"
    return "MEIA"

def consolidar_jogadores(jogadores):
    """Unifica jogadores por nome (ignorando maiúsculas/minúsculas) mantendo notas por posição."""
    consolidados = {}
    if not isinstance(jogadores, dict):
        return consolidados

    for nome_bruto, info in jogadores.items():
        if not isinstance(info, dict):
            continue
        chave = str(nome_bruto or "").strip().lower()
        if not chave:
            continue

        nome_limpo = str(nome_bruto).strip()
        if chave not in consolidados:
            consolidados[chave] = {
                "nome": nome_limpo,
                "posicoes": {}
            }
        else:
            if any(c.isupper() for c in nome_limpo) and not any(c.isupper() for c in consolidados[chave]["nome"]):
                consolidados[chave]["nome"] = nome_limpo

        pos_map = info.get("posicoes", {})
        if not isinstance(pos_map, dict) or not pos_map:
            if "partidas" in info or "soma_notas" in info or "gols" in info or "assistencias" in info:
                pos_antiga = str(info.get("posicao", "MEI") or "MEI").upper().strip()
                pos_map = {
                    pos_antiga: {
                        "partidas": info.get("partidas", 0),
                        "gols": info.get("gols", 0),
                        "assistencias": info.get("assistencias", 0),
                        "soma_notas": info.get("soma_notas", 0.0)
                    }
                }
            else:
                pos_map = {}

        for pos, dados_pos in pos_map.items():
            if not isinstance(dados_pos, dict):
                continue
            pos_u = str(pos or "MEI").upper().strip()
            destino = consolidados[chave]["posicoes"].setdefault(
                pos_u,
                {"partidas": 0, "gols": 0, "assistencias": 0, "soma_notas": 0.0}
            )
            destino["partidas"] += int(dados_pos.get("partidas", 0) or 0)
            destino["gols"] += int(dados_pos.get("gols", 0) or 0)
            destino["assistencias"] += int(dados_pos.get("assistencias", 0) or 0)
            destino["soma_notas"] += float(dados_pos.get("soma_notas", 0.0) or 0.0)

    return consolidados

def calcular_selecao_semana(jogadores):
    """Calcula o melhor jogador de cada categoria usando a média da posição."""
    melhores = {cat: None for cat in ORDEM_CATEGORIAS_MELHORES}
    criterios_melhores = {cat: (-1.0, -1, -1) for cat in ORDEM_CATEGORIAS_MELHORES}

    consolidados = consolidar_jogadores(jogadores)

    for _, info in consolidados.items():
        nome = info["nome"]
        total_partidas = sum(int(d.get("partidas", 0) or 0) for d in info.get("posicoes", {}).values())
        total_gols = sum(int(d.get("gols", 0) or 0) for d in info.get("posicoes", {}).values())
        total_assists = sum(int(d.get("assistencias", 0) or 0) for d in info.get("posicoes", {}).values())

        for pos, dados_pos in info.get("posicoes", {}).items():
            partidas = int(dados_pos.get("partidas", 0) or 0)
            if partidas <= 0:
                continue
            soma_notas = float(dados_pos.get("soma_notas", 0.0) or 0.0)
            media_pos = soma_notas / partidas
            cat = categoria_da_posicao(pos)
            criterio_atual = (media_pos, partidas, total_gols + total_assists)

            if criterio_atual > criterios_melhores[cat]:
                criterios_melhores[cat] = criterio_atual
                melhores[cat] = (
                    nome,
                    pos,
                    media_pos,
                    total_gols,
                    total_assists,
                    total_partidas
                )

    return melhores

def montar_lista_geral_ranking(jogadores):
    """Monta a lista única com todos os jogadores, nota e quantidade de partidas."""
    consolidados = consolidar_jogadores(jogadores)
    itens = []

    for _, info in consolidados.items():
        nome = str(info.get("nome", "")).strip()
        if not nome:
            continue

        total_partidas = 0
        total_gols = 0
        total_assists = 0
        soma_notas_geral = 0.0
        medias_por_pos = []

        for pos, d in info.get("posicoes", {}).items():
            part = int(d.get("partidas", 0) or 0)
            gols_pos = int(d.get("gols", 0) or 0)
            assists_pos = int(d.get("assistencias", 0) or 0)
            soma_pos = float(d.get("soma_notas", 0.0) or 0.0)

            if part > 0:
                total_partidas += part
                total_gols += gols_pos
                total_assists += assists_pos
                soma_notas_geral += soma_pos
                media_pos = soma_pos / part
                medias_por_pos.append((media_pos, part, f"`{pos}` ⭐ **{media_pos:.2f}**"))

        if total_partidas > 0:
            media_geral = soma_notas_geral / total_partidas
            medias_por_pos.sort(key=lambda x: (x[0], x[1]), reverse=True)
            notas_str = " | ".join([item[2] for item in medias_por_pos])
            linha = (
                f"• **{nome}** — ⭐ **{media_geral:.2f}** | 🎮 `{total_partidas}` | "
                f"⚽ `{total_gols}` | 🎯 `{total_assists}` • {notas_str}"
            )
            itens.append(((media_geral, total_partidas, total_gols), linha))

    itens.sort(key=lambda x: x[0], reverse=True)
    return [item[1] for item in itens]

def dividir_linhas_em_blocos(linhas, max_chars=1400, max_linhas_por_bloco=8):
    """Divide a lista geral de jogadores em blocos curtos para criar 2/3, 3/3, 4/4 sem cortar."""
    if not linhas:
        return []

    blocos = []
    atual = []
    chars_atual = 0

    for linha in linhas:
        tam = len(linha) + 1
        if atual and (chars_atual + tam > max_chars or len(atual) >= max_linhas_por_bloco):
            blocos.append("\n".join(atual))
            atual = [linha]
            chars_atual = tam
        else:
            atual.append(linha)
            chars_atual += tam

    if atual:
        blocos.append("\n".join(atual))

    return blocos

def proximo_numero_partida(dados_est):
    partidas = dados_est.get("partidas", [])
    max_num = int(dados_est.get("partidas_totais", 0) or 0)
    for p in partidas:
        try:
            num_p = int(p.get("numero", 0) or 0)
            if num_p > max_num:
                max_num = num_p
        except Exception:
            pass
    return max_num + 1

def registrar_lancamento_jogador(jogadores, nome_digitado, posicao, gols, assistencias, nota):
    chave_existente = None
    for k in jogadores.keys():
        if k.strip().lower() == nome_digitado.lower():
            chave_existente = k
            break

    nome_chave = chave_existente if chave_existente else nome_digitado
    if nome_chave not in jogadores:
        jogadores[nome_chave] = {"posicoes": {}}

    if "posicoes" not in jogadores[nome_chave] or not isinstance(jogadores[nome_chave]["posicoes"], dict):
        pos_antiga = str(jogadores[nome_chave].get("posicao", "MEI") or "MEI").upper()
        jogadores[nome_chave]["posicoes"] = {
            pos_antiga: {
                "partidas": int(jogadores[nome_chave].get("partidas", 0) or 0),
                "gols": int(jogadores[nome_chave].get("gols", 0) or 0),
                "assistencias": int(jogadores[nome_chave].get("assistencias", 0) or 0),
                "soma_notas": float(jogadores[nome_chave].get("soma_notas", 0.0) or 0.0)
            }
        }

    posicoes_dict = jogadores[nome_chave]["posicoes"]
    if posicao not in posicoes_dict:
        posicoes_dict[posicao] = {"partidas": 0, "gols": 0, "assistencias": 0, "soma_notas": 0.0}

    pos_atual = posicoes_dict[posicao]
    pos_atual["partidas"] = int(pos_atual.get("partidas", 0) or 0) + 1
    pos_atual["gols"] = int(pos_atual.get("gols", 0) or 0) + int(gols)
    pos_atual["assistencias"] = int(pos_atual.get("assistencias", 0) or 0) + int(assistencias)
    pos_atual["soma_notas"] = round(float(pos_atual.get("soma_notas", 0.0) or 0.0) + float(nota), 4)

    return nome_chave

def reverter_partida_no_db(dados_est, numero_partida):
    """Remove os dados de uma partida específica pelo número e recalcula estatísticas."""
    partidas = dados_est.get("partidas", [])
    alvo_idx = None
    partida_alvo = None

    for idx, p in enumerate(partidas):
        try:
            if int(p.get("numero", -1)) == int(numero_partida):
                alvo_idx = idx
                partida_alvo = p
                break
        except Exception:
            pass

    if partida_alvo is None or alvo_idx is None:
        return None

    jogadores = dados_est.setdefault("jogadores", {})
    for item in partida_alvo.get("jogadores", []):
        nome = item.get("nome", "")
        pos = str(item.get("posicao", "MEI")).upper()
        gols = int(item.get("gols", 0) or 0)
        assists = int(item.get("assistencias", 0) or 0)
        nota = float(item.get("nota", 0.0) or 0.0)

        chave_existente = None
        for k in jogadores.keys():
            if k.strip().lower() == str(nome).strip().lower():
                chave_existente = k
                break

        if not chave_existente:
            continue

        pos_map = jogadores[chave_existente].get("posicoes", {})
        if pos in pos_map:
            d_pos = pos_map[pos]
            d_pos["partidas"] = max(0, int(d_pos.get("partidas", 0) or 0) - 1)
            d_pos["gols"] = max(0, int(d_pos.get("gols", 0) or 0) - gols)
            d_pos["assistencias"] = max(0, int(d_pos.get("assistencias", 0) or 0) - assists)
            d_pos["soma_notas"] = max(0.0, round(float(d_pos.get("soma_notas", 0.0) or 0.0) - nota, 4))

            if d_pos["partidas"] == 0:
                del pos_map[pos]

        if not pos_map:
            del jogadores[chave_existente]

    partidas.pop(alvo_idx)
    dados_est["partidas_totais"] = max(0, int(dados_est.get("partidas_totais", 0) or 0) - 1)
    return partida_alvo

async def enviar_ranking_atualizado(canal_fallback=None):
    dados_est = normalizar_estrutura_estats(
        carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
    )
    jogadores = dados_est.get("jogadores", {})

    if not jogadores:
        return False

    canal_destino = await obter_canal(CANAL_MELHORES_SEMANA_ID)
    if not canal_destino:
        canal_destino = canal_fallback

    if not canal_destino:
        print("⚠️ Canal de ranking não encontrado para envio.")
        return False

    linhas_gerais = montar_lista_geral_ranking(jogadores)
    blocos_jogadores = dividir_linhas_em_blocos(linhas_gerais, max_chars=1400, max_linhas_por_bloco=8)
    print(f"📊 Total de jogadores no ranking: {len(linhas_gerais)} | Blocos de jogadores: {len(blocos_jogadores)}")

    if not blocos_jogadores:
        return False

    melhores = calcular_selecao_semana(jogadores)
    linhas_melhores = []
    for cat in ORDEM_CATEGORIAS_MELHORES:
        dados_craque = melhores.get(cat)
        if dados_craque:
            nome, pos, media_pos, gols, assists, part = dados_craque
            linhas_melhores.append(
                f"• {ROTULOS_MELHOR[cat]}: **{nome}** (`{pos}`) — ⭐ **{media_pos:.2f}** | 🎮 `{part}` | ⚽ `{gols}` | 🎯 `{assists}`"
            )
        else:
            linhas_melhores.append(f"• {ROTULOS_MELHOR[cat]}: *A definir*")

    legenda_simbolos = (
        "⭐ **Nota / Média** (geral e por posição)\n"
        "🎮 **Partidas jogadas**\n"
        "⚽ **Gols**\n"
        "🎯 **Assistências**\n"
        "Siglas: `ATD`/`ATE`/`ATA` (Ataque) • `MEI`/`ME`/`MD`/`MEE`/`MED`/`MCD`/`MCE`/`ALA` (Meia) • "
        "`VOL`/`VLD`/`VLE` (Volantes) • `ZAG`/`ZGE`/`ZGD`/`LAT`/`LE`/`LD` (Zagueiro) • `GL`/`GOL` (Goleiro)"
    )

    mensagens_enviadas = []
    total_mensagens = 1 + len(blocos_jogadores)

    try:
        titulo_bloco_1 = (
            "🏆 RANKING DA SEMANA — ROI PAU ES"
            if total_mensagens == 1
            else f"🏆 RANKING DA SEMANA — ROI PAU ES (1/{total_mensagens})"
        )
        embed_melhores = discord.Embed(
            title=titulo_bloco_1,
            description=(
                f"Partidas computadas: `{dados_est.get('partidas_totais', 0)}`\n\n"
                "📖 **LEGENDA DOS SÍMBOLOS**\n"
                f"{legenda_simbolos}\n\n"
                "🌟 **MELHORES DA SEMANA POR POSIÇÃO**\n" + "\n".join(linhas_melhores)
            ),
            color=discord.Color.gold()
        )
        embed_melhores.set_footer(text="ROI PAU ES Bot • Atualiza automaticamente a cada partida e via !ranking ⚽🔥")
        msg_1 = await canal_destino.send(embed=embed_melhores)
        mensagens_enviadas.append(msg_1.id)
    except Exception as e:
        print(f"❌ Erro ao enviar Bloco 1 do ranking: {e}")

    for idx_jog, bloco_jog in enumerate(blocos_jogadores, start=2):
        try:
            embed_jog = discord.Embed(
                title=f"🏆 RANKING DA SEMANA — ROI PAU ES ({idx_jog}/{total_mensagens})",
                description=f"📋 **JOGADORES E NOTAS**\n\n{bloco_jog}",
                color=discord.Color.gold()
            )
            embed_jog.set_footer(text="ROI PAU ES Bot • Atualiza automaticamente a cada partida e via !ranking ⚽🔥")
            msg_jog = await canal_destino.send(embed=embed_jog)
            mensagens_enviadas.append(msg_jog.id)
            await asyncio.sleep(0.4)
        except Exception as e:
            print(f"❌ Erro ao enviar bloco {idx_jog}/{total_mensagens} do ranking: {e}")

    if mensagens_enviadas:
        try:
            async for msg in canal_destino.history(limit=30):
                if msg.author.id == bot.user.id and msg.id not in mensagens_enviadas:
                    try:
                        await msg.delete()
                    except Exception:
                        pass
        except Exception as e:
            print(f"⚠️ Aviso ao limpar mensagens antigas do ranking: {e}")

        print(f"✅ Ranking atualizado com {len(mensagens_enviadas)}/{total_mensagens} blocos!")
        return True

    return False

# --- FORMAÇÕES E CONFIGURAÇÕES DE LISTAS ---
FORMAGOES = {
    "352":  {"GOL": 1, "ZAG": 3, "VOL": 2, "ALA": 2, "MEI": 1, "ATA": 2},
    "433":  {"GOL": 1, "LAT": 2, "ZAG": 2, "VOL": 1, "MEI": 2, "ATA": 3},
    "442":  {"GOL": 1, "LAT": 2, "ZAG": 2, "VOL": 2, "ALA": 2, "ATA": 2},
    "4231": {"GOL": 1, "LAT": 2, "ZAG": 2, "VOL": 2, "MEI": 3, "ATA": 1},
    "532":  {"GOL": 1, "LAT": 2, "ZAG": 3, "VOL": 1, "MEI": 2, "ATA": 2},
}

POS_EMOJIS = {
    "GOL": "🧤",
    "LAT": "👟",
    "ZAG": "🛡️",
    "VOL": "🧱",
    "ALA": "⚡",
    "MEI": "⚙️",
    "ATA": "🎯"
}

NOMES_TIMES = ["Time 1", "Time 2", "Time 3", "Time 4"]
EMOJIS_CAP = ["👑", "🎗️", "⭐", "🌟"]

def extrair_id(texto):
    if not texto:
        return None
    match = re.search(r'\d+', str(texto))
    return int(match.group()) if match else None

def jogador_ja_esta_na_lista(titulares, reservas, target_id):
    return any(extrair_id(item['user']) == target_id for item in titulares) or any(extrair_id(item['user']) == target_id for item in reservas)

def gerar_embed_dinamico(titulo, esquema, categoria, titulares, reservas, capitaes, qtd_times_ativos=2, bloqueada_sync=False):
    embed = discord.Embed(
        title=f"📋 {titulo.upper()}",
        description=f"⚽ **Formação:** `{esquema}` (11 por time) | **Foco:** `{categoria}` | 🛡️ **Times Ativos:** `{qtd_times_ativos}` (Máx: 4)\n👥 **Titulares:** `{len(titulares)}` | ⏳ **Reservas:** `{len(reservas)}`\n\u200b",
        color=discord.Color.orange() if bloqueada_sync else discord.Color.green()
    )

    val_capitaes_list = []
    capitaes_int = {int(k): v for k, v in capitaes.items()}
    for i in range(qtd_times_ativos):
        nome_t = NOMES_TIMES[i]
        cap = capitaes_int.get(i) or "*A definir (clique no botão)*"
        emoji_cap = EMOJIS_CAP[i]
        val_capitaes_list.append(f"{emoji_cap} **{nome_t}:** {cap}")

    embed.add_field(name="⭐ CAPITÃES", value="\n".join(val_capitaes_list), inline=False)
    embed.add_field(name="\u200b", value="▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬", inline=False)

    config_formacao = FORMAGOES.get(esquema, FORMAGOES["352"])
    linhas_vagas = []

    for pos, qtd_por_time in config_formacao.items():
        emoji = POS_EMOJIS.get(pos, "⚽")
        limite_vagas = qtd_por_time * qtd_times_ativos

        ocupantes_pos = [item for item in titulares if item['pos'] == pos]

        for i in range(limite_vagas):
            num_str = f" {i+1}" if limite_vagas > qtd_times_ativos else ""
            jogador_nome = ocupantes_pos[i]['user'] if i < len(ocupantes_pos) else "*Vago*"
            linhas_vagas.append(f"{emoji} `{pos}{num_str}:` {jogador_nome}")

    embed.add_field(name="👥 QUADRO DE INSCRITOS", value="\n".join(linhas_vagas), inline=False)
    embed.add_field(name="\u200b", value="▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬", inline=False)

    if reservas:
        linhas_res = []
        for idx, res in enumerate(reservas, start=1):
            emoji = POS_EMOJIS.get(res['pos'], "⚽")
            linhas_res.append(f"`{idx}.` {emoji} `{res['pos']}` — {res['user']}")
        val_reservas = "\n".join(linhas_res)
    else:
        val_reservas = "*Nenhum reserva no momento.*"

    embed.add_field(name="⏳ LISTA DE SUPLENTES / RESERVAS", value=val_reservas, inline=False)
    if bloqueada_sync:
        embed.set_footer(text="⏳ Salvando lista no banco de dados... aguarde 1-2s para liberar os botões.")
    else:
        embed.set_footer(text="Clique nos botões abaixo para preencher a vaga ou escolher os capitães!")
    return embed

class ListaButtonsDinamica(discord.ui.View):
    def __init__(self, esquema="352", qtd_times=2, disabled=False):
        super().__init__(timeout=None)
        esquema_val = str(esquema) if str(esquema) in FORMAGOES else "352"

        for i in range(4):
            nome_t = NOMES_TIMES[i]
            emoji_cap = EMOJIS_CAP[i]
            style = discord.ButtonStyle.primary if i < qtd_times else discord.ButtonStyle.secondary
            self.add_item(discord.ui.Button(
                label=f"Cap. {nome_t}",
                emoji=emoji_cap,
                style=style,
                custom_id=f"btn_cap_time{i+1}",
                row=0,
                disabled=disabled
            ))

        self.add_item(discord.ui.Button(
            label="Sair da Lista",
            emoji="❌",
            style=discord.ButtonStyle.danger,
            custom_id="btn_sair",
            row=1,
            disabled=disabled
        ))

        config_formacao = FORMAGOES[esquema_val]
        row_curr = 2
        count_in_row = 0

        for pos in config_formacao.keys():
            emoji = POS_EMOJIS.get(pos, "⚽")
            btn = discord.ui.Button(
                label=pos,
                emoji=emoji,
                style=discord.ButtonStyle.secondary,
                custom_id=f"btn_pos_{pos}",
                row=row_curr,
                disabled=disabled
            )
            self.add_item(btn)
            count_in_row += 1
            if count_in_row >= 4:
                row_curr += 1
                count_in_row = 0

    async def interaction_check(self, interaction: discord.Interaction) -> bool:
        if not interaction.response.is_done():
            try:
                await interaction.response.defer()
            except discord.NotFound:
                return False

        global listas_ativas
        async with _lock_listas:
            msg_id = int(interaction.message.id)
            if msg_id not in listas_ativas:
                await responder_efemero_seguro(interaction, "⚠️ Esta lista expirou na memória do bot. Crie uma nova com !criarlista.")
                return False

            dados = listas_ativas[msg_id]
            if dados["fechada"]:
                await responder_efemero_seguro(interaction, "🔒 Esta lista já está fechada!")
                return False

            custom_id = interaction.data["custom_id"]
            user_mention = interaction.user.mention
            user_id = interaction.user.id

            esquema_dados = str(dados.get("esquema", "352"))
            config_formacao = FORMAGOES.get(esquema_dados, FORMAGOES["352"])
            qtd_times_ativos = int(dados.get("qtd_times_ativos", 2) or 2)
            capitaes_dict = {int(k): v for k, v in (dados.get("capitaes", {}) or {}).items()}

            if custom_id.startswith("btn_cap_time"):
                time_idx = int(custom_id.replace("btn_cap_time", "")) - 1
                if time_idx >= qtd_times_ativos:
                    await responder_efemero_seguro(interaction, f"⚠️ O Time {time_idx+1} ainda não está aberto!")
                    return False

                nome_t = NOMES_TIMES[time_idx]

                if not jogador_ja_esta_na_lista(dados["titulares"], dados["reservas"], user_id):
                    await responder_efemero_seguro(interaction, f"⚠️ Você precisa estar na lista para ser capitão do **{nome_t}**!")
                    return False

                cap_atual_id = extrair_id(capitaes_dict.get(time_idx))

                if cap_atual_id == user_id:
                    capitaes_dict[time_idx] = None
                elif cap_atual_id is not None:
                    await responder_efemero_seguro(interaction, f"⚠️ O **{nome_t}** já tem um capitão definido!")
                    return False
                else:
                    for k in list(capitaes_dict.keys()):
                        if extrair_id(capitaes_dict.get(k)) == user_id:
                            capitaes_dict[k] = None
                    capitaes_dict[time_idx] = user_mention

                dados["capitaes"] = capitaes_dict

            elif custom_id == "btn_sair":
                usuario_removido = None
                for item in dados["titulares"]:
                    if extrair_id(item['user']) == user_id:
                        usuario_removido = item
                        break

                dados["titulares"] = [item for item in dados["titulares"] if extrair_id(item['user']) != user_id]
                dados["reservas"] = [item for item in dados["reservas"] if extrair_id(item['user']) != user_id]

                if usuario_removido:
                    pos_vaga = usuario_removido['pos']
                    for idx, res in enumerate(dados["reservas"]):
                        if res['pos'] == pos_vaga:
                            promovido = dados["reservas"].pop(idx)
                            dados["titulares"].append(promovido)
                            break

                for k, v in list(capitaes_dict.items()):
                    if extrair_id(v) == user_id:
                        capitaes_dict[k] = None
                dados["capitaes"] = capitaes_dict

            elif custom_id.startswith("btn_pos_"):
                pos_key = custom_id.replace("btn_pos_", "")

                if jogador_ja_esta_na_lista(dados["titulares"], dados["reservas"], user_id):
                    await responder_efemero_seguro(interaction, "⚠️ Você já está inscrito nesta lista!")
                    return False

                qtd_por_time = config_formacao.get(pos_key, 1)
                limite_absoluto_pos = qtd_por_time * 4

                total_posicao = sum(1 for item in dados["titulares"] if item['pos'] == pos_key) + sum(1 for item in dados["reservas"] if item['pos'] == pos_key)

                if total_posicao >= limite_absoluto_pos:
                    await responder_efemero_seguro(interaction, f"⚠️ A posição **{pos_key}** já atingiu o limite máximo absoluto de inscrições ({limite_absoluto_pos} jogadores para 4 times)!")
                    return False

                limite_titulares_pos = qtd_por_time * qtd_times_ativos
                ocupantes_pos = [item for item in dados["titulares"] if item['pos'] == pos_key]

                if len(ocupantes_pos) < limite_titulares_pos:
                    dados["titulares"].append({"user": user_mention, "pos": pos_key})
                else:
                    dados["reservas"].append({"user": user_mention, "pos": pos_key})

            listas_ativas[msg_id] = dados
            agendar_salvar_listas()

            novo_embed = gerar_embed_dinamico(
                dados["titulo"],
                esquema_dados,
                dados["categoria"],
                dados["titulares"],
                dados["reservas"],
                dados["capitaes"],
                qtd_times_ativos
            )

            nova_view = ListaButtonsDinamica(esquema_dados, qtd_times=qtd_times_ativos)
            try:
                await interaction.edit_original_response(embed=novo_embed, view=nova_view)
            except discord.NotFound:
                pass
            return True

@bot.event
async def on_ready():
    print(f"Bot conectado como {bot.user}!")

    for esquema in FORMAGOES.keys():
        for qtd_t in [2, 3, 4]:
            bot.add_view(ListaButtonsDinamica(esquema, qtd_times=qtd_t))

    if CANAL_AVISO_ID:
        channel = await obter_canal(CANAL_AVISO_ID)
        if channel:
            try:
                ultima_versao = ""
                if os.path.exists(ARQUIVO_VERSAO):
                    with open(ARQUIVO_VERSAO, "r", encoding="utf-8") as f:
                        ultima_versao = f.read().strip()

                if ultima_versao != VERSAO_ATUAL:
                    changelog_msg = (
                        f"🚀 **ROI PAU ES Bot atualizado com sucesso!** (Versão {VERSAO_ATUAL})\n\n"
                        "📋 **O que há de novo:**\n"
                        "• **Criação Segura:** Lista salva no banco antes de liberar os botões de clique.\n"
                        "• **Cache + Salvamento em Lote (5s):** Cliques instantâneos na memória com upload agrupado ao Supabase.\n"
                        "• **Posições FC 27:** `MEE` e `MED` liberadas no canal de estatísticas."
                    )
                    await channel.send(changelog_msg)

                    with open(ARQUIVO_VERSAO, "w") as f:
                        f.write(VERSAO_ATUAL)
                else:
                    await channel.send("🤖 **ROI PAU ES Bot** reiniciado e operando perfeitamente! ⚽🔥")

            except Exception as e:
                print(f"Erro ao enviar mensagem de aviso no canal: {e}")

@bot.event
async def on_raw_reaction_add(payload):
    if payload.user_id == bot.user.id:
        return

    if payload.channel_id == CANAL_AVISO_ID:
        if str(payload.emoji) == "✅":
            try:
                channel = await obter_canal(payload.channel_id)
                if channel:
                    message = await channel.fetch_message(payload.message_id)
                    if message.author.id == bot.user.id:
                        await message.delete()
            except Exception as e:
                print(f"Erro ao tentar apagar mensagem via reação: {e}")

# --- LISTENER AUTOMÁTICO DO CANAL FECHADO DE DADOS ---
@bot.event
async def on_message(message):
    if message.author.bot:
        return

    if message.channel.id == CANAL_DADOS_FECHADO_ID:
        conteudo = message.content.strip()

        if conteudo.lower() == "!relatoriodasemana":
            global estatisticas_cla
            estatisticas_cla = normalizar_estrutura_estats(
                carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
            )
            jogadores = estatisticas_cla.get("jogadores", {})
            if not jogadores:
                await message.channel.send("⚠️ Não há dados estatísticos registrados para gerar o relatório!", delete_after=10)
                return

            melhores = calcular_selecao_semana(jogadores)

            canal_ranking = await obter_canal(CANAL_MELHORES_SEMANA_ID)
            if canal_ranking:
                embed_rel = discord.Embed(
                    title="🎉 PREMIAÇÃO — SELEÇÃO DA SEMANA ROI PAU ES 🏆",
                    description="Parabéns aos craques que dominaram as partidas e foram elogiados em suas posições! 🌟\n\u200b",
                    color=discord.Color.brand_green()
                )

                for cat in ORDEM_CATEGORIAS_MELHORES:
                    dados_craque = melhores.get(cat)
                    if dados_craque:
                        nome, pos, media, gols, assists, part = dados_craque
                        txt_craque = (
                            f"👑 **{nome}** (`{pos}`)\n"
                            f"⭐ Média: **{media:.2f}** | 🎮 Jogos: `{part}` | ⚽ Gols: `{gols}` | 🎯 Assists: `{assists}`"
                        )
                        embed_rel.add_field(name=ROTULOS_MELHOR[cat], value=txt_craque, inline=False)

                embed_rel.set_footer(text="ROI PAU ES • O ciclo semanal foi encerrado e zerado para a próxima temporada! ⚽🔥")
                await canal_ranking.send(embed=embed_rel)

            estatisticas_cla = {"jogadores": {}, "partidas": [], "partidas_totais": 0}
            salvar_estats()

            await message.add_reaction("✅")
            await message.channel.send("🏆 **Relatório final gerado com sucesso!** O banco de dados estatístico foi zerado e está pronto para um novo ciclo.", delete_after=15)
            return

        if conteudo.lower().startswith("!apagarpartida") or conteudo.lower() == "!partidas":
            await bot.process_commands(message)
            return

        linhas = conteudo.split("\n")
        jogadores_processados = []
        erros_linhas = []

        estatisticas_cla = normalizar_estrutura_estats(
            carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
        )

        for linha in linhas:
            if not linha.strip():
                continue
            partes = [p.strip() for p in linha.split("|")]
            if len(partes) >= 5:
                try:
                    nome_digitado = partes[0].strip()
                    posicao = partes[1].upper()

                    posicoes_validas = [
                        "ATD", "ATE", "ATA", "GL", "GOL", "ZAG", "ZGE", "ZGD",
                        "LAT", "LE", "LD", "VLE", "VLD", "VOL", "MEI", "ME", "MD",
                        "MEE", "MED", "ALA", "MCE", "MCD"
                    ]
                    if posicao not in posicoes_validas:
                        erros_linhas.append(f"{linha} (Posição '{posicao}' inválida)")
                        continue

                    gols = int(partes[2])
                    assistencias = int(partes[3])
                    nota = float(partes[4].replace(",", "."))

                    jogadores = estatisticas_cla.setdefault("jogadores", {})
                    nome_chave = registrar_lancamento_jogador(jogadores, nome_digitado, posicao, gols, assistencias, nota)
                    jogadores_processados.append((nome_chave, posicao, gols, assistencias, nota))
                except Exception:
                    erros_linhas.append(linha)
            else:
                if not linha.startswith("!"):
                    erros_linhas.append(linha)

        if erros_linhas:
            erro_txt = "\n".join([f"• `{l}`" for l in erros_linhas])
            await message.channel.send(
                f"❌ **Erro de formação ou posição detectado!** Verifique as linhas abaixo:\n{erro_txt}\n\n"
                "⚠️ *Nenhuma partida foi computada para proteger o ranking.* Corrija e envie novamente!",
                delete_after=20
            )
            return

        if jogadores_processados:
            num_partida = proximo_numero_partida(estatisticas_cla)
            msg_res_id = None

            canal_res = await obter_canal(CANAL_RESULTADOS_ID)
            if canal_res:
                embed_res = discord.Embed(
                    title=f"📊 Resultado da Partida #{num_partida} — ROI PAU ES",
                    color=discord.Color.green()
                )
                resumo_txt = []
                for jp in jogadores_processados:
                    resumo_txt.append(f"• **{jp[0]}** (`{jp[1]}`) — ⭐ {jp[4]} | ⚽ {jp[2]} | 🎯 {jp[3]}")
                embed_res.add_field(name=f"Destaques do Jogo — Partida #{num_partida}", value="\n".join(resumo_txt), inline=False)
                embed_res.set_footer(text=f"Partida #{num_partida} • Para desfazer use !apagarpartida {num_partida}")
                msg_res = await canal_res.send(embed=embed_res)
                msg_res_id = msg_res.id

            estatisticas_cla.setdefault("partidas", []).append({
                "numero": num_partida,
                "msg_resultado_id": msg_res_id,
                "jogadores": [
                    {
                        "nome": jp[0],
                        "posicao": jp[1],
                        "gols": jp[2],
                        "assistencias": jp[3],
                        "nota": jp[4]
                    }
                    for jp in jogadores_processados
                ]
            })
            estatisticas_cla["partidas_totais"] = int(estatisticas_cla.get("partidas_totais", 0) or 0) + 1
            salvar_estats()

            await enviar_ranking_atualizado()
            await message.add_reaction("✅")
            return
        else:
            await message.channel.send("⚠️ Nenhuma linha válida encontrada no formato `Nome | Posição | Gols | Assistências | Nota`!", delete_after=10)

    await bot.process_commands(message)

@bot.command(name="comandos")
async def comandos(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    embed = discord.Embed(
        title="⚽ PAINEL DE COMANDOS — ROI PAU ES",
        description="Lista completa de comandos e funcionalidades oficiais para gerenciar os treinos e campeonatos:\n\u200b",
        color=discord.Color.blue()
    )

    embed.add_field(
        name="📋 Gestão de Listas",
        value=(
            "`!criarlista <esquema>;<foco>;<titulo>;...`\n> Cria a convocação oficial com 2 times ativos e restantes na reserva.\n"
            "`!listasativas` ou `!ativas`\n> Envia no canal de avisos o resumo de todas as convocações abertas.\n"
            "`!reabrir` ou `!restaurar`\n> Reabre e restaura a última lista do canal.\n"
            "`!limparmortas`\n> Remove do sistema listas cujas mensagens já foram apagadas no Discord.\n"
            "`!limpar`\n> Limpa e reseta todos os inscritos e reservas da lista ativa.\n"
            "`!fecharlista`\n> Encerra as inscrições, processa capitães, sorteia os times e programa limpeza de 24h."
        ),
        inline=False
    )

    embed.add_field(
        name="📊 Estatísticas, Partidas & Relatório Semanal",
        value=(
            "`!ranking`\n> Publica a legenda e os melhores da semana no 1º bloco e os demais jogadores nos blocos seguintes (também atualiza sozinho a cada partida).\n"
            "`!partidas`\n> Lista as partidas numeradas (`#1`, `#2`...) registradas no ciclo atual.\n"
            "`!apagarpartida <número>`\n> Desfaz a partida informada (ex.: `!apagarpartida 9`), remove os dados dela e atualiza o ranking.\n"
            "`!relatoriodasemana` (No canal fechado de dados)\n> Gera o relatório final premiando os melhores de cada posição, publica no canal de melhores da semana e **zera o banco** para um novo ciclo!"
        ),
        inline=False
    )

    embed.add_field(
        name="⚙️ Comandos Avançados & Simulação",
        value=(
            "`!simular <quantidade>`\n> Cria jogadores virtuais respeitando estritamente o teto máximo por posição.\n"
            "`!addtime 3` ou `!addtime 4`\n> Abre o 3º ou 4º time, atualizando os botões de capitães e promovendo os reservas.\n"
            "`!remover @Jogador`\n> Remove um participante específico da lista ativa."
        ),
        inline=False
    )

    embed.add_field(
        name="🛠️ Sistema & Diagnóstico",
        value=(
            "`!teste`\n> Verifica a latência (ping) e o status operacional do bot.\n"
            "💡 **Dica de Relatório:** Reaja com `✅` em qualquer mensagem do bot no canal de avisos para apagá-la instantaneamente!"
        ),
        inline=False
    )

    embed.set_footer(text="ROI PAU ES Bot • Gestão inteligente de elencos ⚽🔥")
    await ctx.send(embed=embed)

@bot.command(name="partidas")
async def listar_partidas(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    dados_est = normalizar_estrutura_estats(
        carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
    )
    partidas = dados_est.get("partidas", [])
    if not partidas:
        await ctx.send(
            f"ℹ️ Total de partidas computadas: `{dados_est.get('partidas_totais', 0)}` (sem histórico detalhado anterior).",
            delete_after=12
        )
        return

    linhas = []
    for p in partidas[-15:]:
        num = p.get("numero", "?")
        jog_p = p.get("jogadores", [])
        gols_p = sum(int(j.get("gols", 0) or 0) for j in jog_p)
        assists_p = sum(int(j.get("assistencias", 0) or 0) for j in jog_p)
        linhas.append(f"• **Partida #{num}** — `{len(jog_p)}` jogadores | ⚽ `{gols_p}` | 🎯 `{assists_p}`")

    embed = discord.Embed(
        title="🗂️ PARTIDAS REGISTRADAS — ROI PAU ES",
        description="\n".join(linhas),
        color=discord.Color.blurple()
    )
    embed.set_footer(text="Use !apagarpartida <número> para remover uma partida duplicada.")
    await ctx.send(embed=embed, delete_after=25)

@bot.command(name="apagarpartida")
async def apagar_partida(ctx, numero: int = None):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    if numero is None or numero <= 0:
        await ctx.send("⚠️ **Uso correto:** `!apagarpartida <número>` (ex.: `!apagarpartida 9`)", delete_after=12)
        return

    global estatisticas_cla
    estatisticas_cla = normalizar_estrutura_estats(
        carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
    )

    partida_removida = reverter_partida_no_db(estatisticas_cla, numero)
    if not partida_removida:
        await ctx.send(f"⚠️ Partida **#{numero}** não encontrada no histórico salvo!", delete_after=12)
        return

    salvar_estats()

    msg_res_id = partida_removida.get("msg_resultado_id")
    if msg_res_id:
        canal_res = await obter_canal(CANAL_RESULTADOS_ID)
        if canal_res:
            try:
                msg_res = await canal_res.fetch_message(int(msg_res_id))
                await msg_res.delete()
            except Exception:
                pass

    await enviar_ranking_atualizado()
    await ctx.send(
        f"🗑️ **Partida #{numero} apagada com sucesso!** Estatísticas revertidas e ranking atualizado.",
        delete_after=15
    )

@bot.command(name="listasativas", aliases=["ativas"])
async def listas_ativas_cmd(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        await flush_listas_agora(forcar=False)
        abertas = {mid: dados for mid, dados in listas_ativas.items() if not dados["fechada"]}

    if not abertas:
        await ctx.send("⚠️ Não há nenhuma lista de convocação aberta no momento!", delete_after=10)
        return

    embed = discord.Embed(
        title="📋 CONVOCAÇÕES ABERTAS — ROI PAU ES",
        description=f"Total de listas ativas salvas: `{len(abertas)}`\n\u200b",
        color=discord.Color.gold()
    )

    for mid, dados in abertas.items():
        canal = await obter_canal(dados["channel_id"])
        nome_canal = f"<#{dados['channel_id']}>" if canal else "Canal desconhecido"

        info_txt = (
            f"🏟️ **Canal:** {nome_canal}\n"
            f"⚽ **Formação:** `{dados['esquema']}` | **Foco:** `{dados['categoria']}`\n"
            f"👥 **Titulares Inscritos:** `{len(dados['titulares'])}` | ⏳ **Reservas:** `{len(dados['reservas'])}`\n"
            f"🔗 [Ir para a Mensagem da Lista](https://discord.com/channels/{ctx.guild.id}/{dados['channel_id']}/{mid})"
        )
        embed.add_field(name=f"📌 {dados['titulo']}", value=info_txt, inline=False)

    embed.set_footer(text="ROI PAU ES Bot • Gestão inteligente de elencos ⚽🔥")

    canal_aviso = await obter_canal(CANAL_AVISO_ID)
    if canal_aviso:
        await canal_aviso.send(embed=embed)
    else:
        await ctx.send(embed=embed)

@bot.command(name="reabrir", aliases=["restaurar"])
async def reabrir_lista(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        msg_id_alvo = None
        dados_alvo = None
        for mid, dados in reversed(list(listas_ativas.items())):
            if dados["channel_id"] == ctx.channel.id:
                msg_id_alvo = mid
                dados_alvo = dados
                break

        if not msg_id_alvo or not dados_alvo:
            await ctx.send("⚠️ Nenhuma lista encontrada neste canal para restaurar!", delete_after=10)
            return

        dados_alvo["fechada"] = False
        nova_view = ListaButtonsDinamica(dados_alvo["esquema"], qtd_times=dados_alvo["qtd_times_ativos"])

        channel = await obter_canal(dados_alvo["channel_id"])

        try:
            msg = await channel.fetch_message(msg_id_alvo)
            novo_embed = gerar_embed_dinamico(
                dados_alvo["titulo"], dados_alvo["esquema"], dados_alvo["categoria"],
                dados_alvo["titulares"], dados_alvo["reservas"], dados_alvo["capitaes"], dados_alvo["qtd_times_ativos"]
            )
            await msg.edit(embed=novo_embed, view=nova_view)
            await ctx.send("🔄 **Lista reaberta e restaurada com sucesso!**", delete_after=12)
        except (discord.NotFound, discord.HTTPException):
            novo_embed = gerar_embed_dinamico(
                dados_alvo["titulo"], dados_alvo["esquema"], dados_alvo["categoria"],
                dados_alvo["titulares"], dados_alvo["reservas"], dados_alvo["capitaes"], dados_alvo["qtd_times_ativos"]
            )
            nova_msg = await channel.send(content="@everyone", embed=novo_embed, view=nova_view)

            del listas_ativas[msg_id_alvo]
            listas_ativas[nova_msg.id] = dados_alvo
            await ctx.send("🔄 **A mensagem anterior tinha sido apagada!** Recriei a lista atualizada com sucesso.", delete_after=12)

        await flush_listas_agora(forcar=True)

@bot.command(name="limparmortas")
async def limpar_mortas(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        removidas = 0
        ids_para_remover = []

        for mid, dados in list(listas_ativas.items()):
            canal_id = dados.get("channel_id")
            canal = await obter_canal(canal_id)

            if not canal:
                ids_para_remover.append(mid)
                removidas += 1
                continue

            try:
                await canal.fetch_message(mid)
            except discord.NotFound:
                ids_para_remover.append(mid)
                removidas += 1
            except discord.Forbidden:
                pass
            except Exception:
                pass

        for mid in ids_para_remover:
            del listas_ativas[mid]

        if removidas > 0:
            await flush_listas_agora(forcar=True)
            await ctx.send(f"🧹 **Limpeza concluída!** `{removidas}` listas órfãs/apagadas foram removidas do sistema.", delete_after=12)
        else:
            await ctx.send("✨ **Tudo limpo!** Nenhuma lista órfã encontrada no sistema.", delete_after=10)

@bot.command(name="teste")
async def teste(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    ping_ms = round(bot.latency * 1000)
    est_db = normalizar_estrutura_estats(
        carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
    )

    feedback_msg = (
        "🤖 **DIAGNÓSTICO E TESTE DO BOT ROI PAU ES (NUVEM)** ⚽\n\n"
        f"🟢 **Status da Conexão:** Online e Operacional (PostgreSQL)\n"
        f"⚡ **Latência (Ping):** `{ping_ms}ms`\n"
        f"📋 **Listas Ativas Salvas:** `{len(listas_ativas)}`\n"
        f"📊 **Partidas Registradas no Banco (Nuvem):** `{est_db.get('partidas_totais', 0)}`\n"
        f"🔒 **Comandos:** `!comandos`, `!listasativas`, `!reabrir`, `!limparmortas`, `!criarlista`, `!limpar`, `!simular`, `!addtime`, `!fecharlista`, `!remover`, `!ranking`, `!partidas`, `!apagarpartida`, `!relatoriodasemana`, `!teste` — **Tudo OK!**"
    )

    await ctx.send(feedback_msg, delete_after=15)

@bot.command(name="ranking")
async def ranking_cmd(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    dados_est = normalizar_estrutura_estats(
        carregar_do_db("estatisticas_cla", {"jogadores": {}, "partidas": [], "partidas_totais": 0})
    )
    if not dados_est.get("jogadores"):
        await ctx.send("⚠️ Ainda não há estatísticas salvas no banco.", delete_after=10)
        return

    enviou = await enviar_ranking_atualizado(canal_fallback=ctx.channel)
    if enviou:
        await ctx.send("✅ Ranking enviado com sucesso!", delete_after=8)
    else:
        await ctx.send("⚠️ Não foi possível enviar o ranking agora.", delete_after=10)

@bot.command(name="criarlista")
async def criar_lista(ctx, *, args):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    try:
        params = [p.strip() for p in args.split(";")]
        esquema, categoria, titulo, _, _, _ = params

        titulares = []
        reservas = []
        capitaes = {0: None, 1: None, 2: None, 3: None}
        qtd_times_ativos = 2

        view_bloqueada = ListaButtonsDinamica(esquema, qtd_times=qtd_times_ativos, disabled=True)
        embed_bloqueado = gerar_embed_dinamico(
            titulo, esquema, categoria, titulares, reservas, capitaes, qtd_times_ativos, bloqueada_sync=True
        )

        msg = await ctx.send(content="@everyone", embed=embed_bloqueado, view=view_bloqueada)

        global listas_ativas
        async with _lock_listas:
            listas_ativas[int(msg.id)] = {
                "titulo": titulo,
                "esquema": esquema,
                "categoria": categoria,
                "titulares": titulares,
                "reservas": reservas,
                "capitaes": capitaes,
                "channel_id": ctx.channel.id,
                "fechada": False,
                "qtd_times_ativos": qtd_times_ativos
            }
            await flush_listas_agora(forcar=True)

        view_ativa = ListaButtonsDinamica(esquema, qtd_times=qtd_times_ativos, disabled=False)
        embed_ativo = gerar_embed_dinamico(
            titulo, esquema, categoria, titulares, reservas, capitaes, qtd_times_ativos, bloqueada_sync=False
        )
        try:
            await msg.edit(embed=embed_ativo, view=view_ativa)
        except Exception:
            pass
    except Exception:
        await ctx.send("⚠️ **Formato inválido!** Use: `!criarlista 352;mei;LIGA CLUBS das 17h;2;0;1`")

@bot.command(name="limpar")
async def limpar(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        msg_id = None
        if ctx.message.reference:
            msg_id = int(ctx.message.reference.message_id)
        else:
            for mid, dados in reversed(list(listas_ativas.items())):
                if dados["channel_id"] == ctx.channel.id and not dados["fechada"]:
                    msg_id = int(mid)
                    break

        if not msg_id or msg_id not in listas_ativas:
            await ctx.send("⚠️ Nenhuma lista ativa encontrada para limpar!", delete_after=10)
            return

        dados = listas_ativas[msg_id]
        dados["titulares"] = []
        dados["reservas"] = []
        dados["qtd_times_ativos"] = 2
        dados["capitaes"] = {i: None for i in range(4)}
        await flush_listas_agora(forcar=True)

    nova_view = ListaButtonsDinamica(dados["esquema"], qtd_times=2)

    channel = await obter_canal(dados["channel_id"])
    try:
        msg = await channel.fetch_message(msg_id)
        novo_embed = gerar_embed_dinamico(
            dados["titulo"], dados["esquema"], dados["categoria"],
            dados["titulares"], dados["reservas"], dados["capitaes"], dados["qtd_times_ativos"]
        )
        await msg.edit(embed=novo_embed, view=nova_view)
    except Exception:
        pass

    await ctx.send("🧹 **Lista limpa com sucesso!** Todos os inscritos, reservas e capitães foram resetados.", delete_after=10)

@bot.command(name="simular")
async def simular(ctx, quantidade: int):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        msg_id = None
        if ctx.message.reference:
            msg_id = int(ctx.message.reference.message_id)
        else:
            for mid, dados in reversed(list(listas_ativas.items())):
                if dados["channel_id"] == ctx.channel.id and not dados["fechada"]:
                    msg_id = int(mid)
                    break

        if not msg_id or msg_id not in listas_ativas:
            await ctx.send("⚠️ Crie uma lista primeiro com `!criarlista` antes de simular!", delete_after=10)
            return

        dados = listas_ativas[msg_id]
        esquema = dados["esquema"]
        config_formacao = FORMAGOES.get(esquema, FORMAGOES["352"])

        qtd_times_atuais = dados["qtd_times_ativos"]
        vagas_titulares_atuais = sum(config_formacao.values()) * qtd_times_atuais

        limites_absolutos = {pos: qtd * 4 for pos, qtd in config_formacao.items()}
        contagem_atual = {pos: 0 for pos in config_formacao.keys()}

        titulares = []
        reservas = []

        for i in range(1, quantidade + 1):
            nome_simulado = f"🤖 Jogador {i}"

            pos_escolhida = None
            for pos, limite in limites_absolutos.items():
                if contagem_atual[pos] < limite:
                    pos_escolhida = pos
                    break

            if not pos_escolhida:
                break

            contagem_atual[pos_escolhida] += 1

            if len(titulares) < vagas_titulares_atuais and sum(1 for item in titulares if item['pos'] == pos_escolhida) < config_formacao[pos_escolhida] * qtd_times_atuais:
                titulares.append({"user": nome_simulado, "pos": pos_escolhida})
            else:
                reservas.append({"user": nome_simulado, "pos": pos_escolhida})

        dados["titulares"] = titulares
        dados["reservas"] = reservas
        await flush_listas_agora(forcar=True)

    channel = await obter_canal(dados["channel_id"])
    try:
        msg = await channel.fetch_message(msg_id)
        novo_embed = gerar_embed_dinamico(
            dados["titulo"], dados["esquema"], dados["categoria"],
            dados["titulares"], dados["reservas"], dados["capitaes"], dados["qtd_times_ativos"]
        )
        await msg.edit(embed=novo_embed, view=ListaButtonsDinamica(esquema, qtd_times=qtd_times_atuais))
    except Exception:
        pass

    await ctx.send(f"🧪 **Simulação concluída!** Inseridos `{len(titulares) + len(reservas)}` jogadores respeitando estritamente o teto máximo por posição.", delete_after=10)

@bot.command(name="addtime")
async def addtime(ctx, numero_time: int):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    if numero_time not in [3, 4]:
        await ctx.send("⚠️ Você só pode adicionar o `3` ou o `4` time!", delete_after=10)
        return

    global listas_ativas
    async with _lock_listas:
        msg_id = None
        if ctx.message.reference:
            msg_id = int(ctx.message.reference.message_id)
        else:
            for mid, dados in reversed(list(listas_ativas.items())):
                if dados["channel_id"] == ctx.channel.id and not dados["fechada"]:
                    msg_id = int(mid)
                    break

        if not msg_id or msg_id not in listas_ativas:
            await ctx.send("⚠️ Nenhuma lista ativa encontrada!", delete_after=10)
            return

        dados = listas_ativas[msg_id]

        if dados["qtd_times_ativos"] >= numero_time:
            await ctx.send(f"⚠️ O **Time {numero_time}** já está aberto!", delete_after=10)
            return

        dados["qtd_times_ativos"] = numero_time

        esquema = dados["esquema"]
        config_formacao = FORMAGOES.get(esquema, FORMAGOES["352"])

        novos_reservas = []
        for res in dados["reservas"]:
            pos_key = res['pos']
            qtd_por_time = config_formacao.get(pos_key, 1)
            limite_titulares_pos = qtd_por_time * dados["qtd_times_ativos"]
            ocupantes_pos_atual = sum(1 for item in dados["titulares"] if item['pos'] == pos_key)

            if ocupantes_pos_atual < limite_titulares_pos:
                dados["titulares"].append(res)
            else:
                novos_reservas.append(res)

        dados["reservas"] = novos_reservas

        nova_view = ListaButtonsDinamica(dados["esquema"], qtd_times=dados["qtd_times_ativos"])

        channel = await obter_canal(dados["channel_id"])
        try:
            msg = await channel.fetch_message(msg_id)
            novo_embed = gerar_embed_dinamico(
                dados["titulo"], dados["esquema"], dados["categoria"],
                dados["titulares"], dados["reservas"], dados["capitaes"], dados["qtd_times_ativos"]
            )
            await msg.edit(embed=novo_embed, view=nova_view)
        except Exception:
            novo_embed = gerar_embed_dinamico(
                dados["titulo"], dados["esquema"], dados["categoria"],
                dados["titulares"], dados["reservas"], dados["capitaes"], dados["qtd_times_ativos"]
            )
            nova_msg = await channel.send(content="@everyone", embed=novo_embed, view=nova_view)
            del listas_ativas[msg_id]
            listas_ativas[int(nova_msg.id)] = dados

        await flush_listas_agora(forcar=True)

    await ctx.send(f"🛡️ **TIME {numero_time} ABERTO!** Botões de capitães atualizados e reservas promovidos respeitando a ordem e posição exata.", delete_after=12)

@bot.command(name="remover")
async def remover(ctx, member: discord.Member = None):
    if not member and ctx.message.mentions:
        member = ctx.message.mentions[0]

    if not member:
        await ctx.send("⚠️ **Uso correto:** Digite `!remover @Jogador`")
        return

    global listas_ativas
    async with _lock_listas:
        msg_id = None
        if ctx.message.reference:
            msg_id = int(ctx.message.reference.message_id)
        else:
            for mid, dados in reversed(list(listas_ativas.items())):
                if dados["channel_id"] == ctx.channel.id and not dados["fechada"]:
                    msg_id = int(mid)
                    break

        if not msg_id or msg_id not in listas_ativas:
            await ctx.send("⚠️ Nenhuma lista ativa encontrada!")
            return

        dados = listas_ativas[msg_id]
        user_id = member.id
        capitaes_dict = {int(k): v for k, v in dados["capitaes"].items()}

        usuario_removido = None
        for item in dados["titulares"]:
            if extrair_id(item['user']) == user_id:
                usuario_removido = item
                break

        dados["titulares"] = [item for item in dados["titulares"] if extrair_id(item['user']) != user_id]
        dados["reservas"] = [item for item in dados["reservas"] if extrair_id(item['user']) != user_id]

        if usuario_removido:
            pos_vaga = usuario_removido['pos']
            for idx, res in enumerate(dados["reservas"]):
                if res['pos'] == pos_vaga:
                    promovido = dados["reservas"].pop(idx)
                    dados["titulares"].append(promovido)
                    break

        for k, v in list(capitaes_dict.items()):
            if extrair_id(v) == user_id:
                capitaes_dict[k] = None
        dados["capitaes"] = capitaes_dict
        await flush_listas_agora(forcar=True)

    channel = await obter_canal(dados["channel_id"])
    try:
        msg = await channel.fetch_message(msg_id)
        novo_embed = gerar_embed_dinamico(dados["titulo"], dados["esquema"], dados["categoria"], dados["titulares"], dados["reservas"], dados["capitaes"], dados["qtd_times_ativos"])
        await msg.edit(embed=novo_embed, view=ListaButtonsDinamica(dados["esquema"], qtd_times=dados["qtd_times_ativos"]))
    except Exception:
        pass

    try:
        await ctx.message.delete()
    except Exception:
        pass

@bot.command(name="fecharlista")
async def fechar_lista(ctx):
    try:
        await ctx.message.delete()
    except Exception:
        pass

    global listas_ativas
    async with _lock_listas:
        msg_id = None
        if ctx.message.reference:
            msg_id = int(ctx.message.reference.message_id)
        else:
            for mid, dados in reversed(list(listas_ativas.items())):
                if dados["channel_id"] == ctx.channel.id and not dados["fechada"]:
                    msg_id = int(mid)
                    break

        if not msg_id or msg_id not in listas_ativas:
            await ctx.send("⚠️ Nenhuma lista aberta foi encontrada para fechar!")
            return

        dados = listas_ativas[msg_id]
        dados["fechada"] = True

    esquema = dados["esquema"]
    config_formacao = FORMAGOES.get(esquema, FORMAGOES["352"])
    qtd_times = dados["qtd_times_ativos"]

    times_montados = [{pos: [] for pos in config_formacao.keys()} for _ in range(qtd_times)]
    capitaes_atribuidos = {int(k): v for k, v in dados["capitaes"].items()}

    todos_candidatos = list(dados["titulares"]) + list(dados["reservas"])
    todos_participantes = [item['user'] for item in todos_candidatos]

    for i in range(qtd_times):
        cap_str = capitaes_atribuidos.get(i)
        if cap_str and "*A definir" not in str(cap_str) and "*Nenhum" not in str(cap_str):
            cap_id = extrair_id(cap_str)
            encontrado = None
            for item in todos_candidatos:
                if extrair_id(item['user']) == cap_id:
                    encontrado = item
                    break
            if encontrado:
                todos_candidatos.remove(encontrado)
                pos = encontrado['pos']
                if len(times_montados[i][pos]) < config_formacao[pos]:
                    times_montados[i][pos].append(encontrado['user'])
                else:
                    alocado_alt = False
                    for p in config_formacao.keys():
                        if len(times_montados[i][p]) < config_formacao[p]:
                            times_montados[i][p].append(encontrado['user'])
                            alocado_alt = True
                            break
                    if not alocado_alt:
                        todos_candidatos.append(encontrado)

    random.shuffle(todos_candidatos)
    novos_reservas = []

    for item in todos_candidatos:
        pos = item['pos']
        times_com_vaga_pos = [i for i in range(qtd_times) if len(times_montados[i][pos]) < config_formacao[pos]]

        if times_com_vaga_pos:
            times_com_vaga_pos.sort(key=lambda t: sum(len(lst) for lst in times_montados[t].values()))
            t_escolhido = times_com_vaga_pos[0]
            times_montados[t_escolhido][pos].append(item['user'])
        else:
            vagas_livres = []
            for i in range(qtd_times):
                for p in config_formacao.keys():
                    if len(times_montados[i][p]) < config_formacao[p]:
                        vagas_livres.append((i, p))

            if vagas_livres:
                vagas_livres.sort(key=lambda item_vaga: sum(len(lst) for lst in times_montados[item_vaga[0]].values()))
                t_escolhido, p_escolhida = vagas_livres[0]
                times_montados[t_escolhido][p_escolhida].append(item['user'])
            else:
                novos_reservas.append(item)

    dados["reservas"] = novos_reservas
    async with _lock_listas:
        listas_ativas[msg_id] = dados
        await flush_listas_agora(forcar=True)

    for i in range(qtd_times):
        if i not in capitaes_atribuidos or not capitaes_atribuidos[i] or "*A definir" in str(capitaes_atribuidos[i]):
            candidatos = [j for v in times_montados[i].values() for j in v]
            if candidatos:
                capitaes_atribuidos[i] = random.choice(candidatos)
            else:
                capitaes_atribuidos[i] = "*Nenhum*"

    channel = await obter_canal(dados["channel_id"])
    try:
        try:
            msg = await channel.fetch_message(msg_id)
            await msg.edit(view=None)
        except Exception:
            pass

        mensagem_escalacao = f"🔒 **ESCALAÇÃO FINALIZADA ({qtd_times} TIMES DE 11 JOGADORES)!**\n\n"

        for idx in range(qtd_times):
            nome_time = NOMES_TIMES[idx]
            capitao = capitaes_atribuidos.get(idx, "*Nenhum*")

            membros_linhas = []
            for pos, lista_jogadores in times_montados[idx].items():
                emoji = POS_EMOJIS.get(pos, "⚽")
                for j in lista_jogadores:
                    membros_linhas.append(f"> {emoji} **{pos}:** {j}")

            elenco_str = "\n".join(membros_linhas) if membros_linhas else "> *Nenhum jogador*"

            mensagem_escalacao += f"🛡️ **{nome_time.upper()}** (👑 Cap: {capitao})\n"
            mensagem_escalacao += f"👥 **Elenco (11/11):**\n{elenco_str}\n"
            mensagem_escalacao += f"🔊 **Call:** Entrar na call do **{nome_time}**\n"
            mensagem_escalacao += "▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬▬\n\n"

        if dados["reservas"]:
            res_str = ", ".join([f"{item['user']} ({item['pos']})" for item in dados["reservas"]])
            mensagem_escalacao += f"⏳ **Suplentes / Reservas:** {res_str}\n"

        msg_escalacao_enviada = await ctx.send(mensagem_escalacao)

        relatorio_msg_enviada = None
        canal_escalacao = await obter_canal(CANAL_ESCALACAO_ID)
        if canal_escalacao:
            participantes_str = ", ".join(todos_participantes) if todos_participantes else "*Nenhum participante*"
            relatorio_msg = (
                f"📋 **RELATÓRIO DE ESCALAÇÃO — {dados['titulo'].upper()}** ⚽\n\n"
                f"🏆 **Muito obrigado a todos os jogadores que colaram e participaram da lista de hoje!**\n"
                f"👥 **Participantes ({len(todos_participantes)}):** {participantes_str}\n\n"
                f"🔥 *Bom jogo e ótima resenha a todos os membros do ROI PAU ES!*"
            )
            relatorio_msg_enviada = await canal_escalacao.send(relatorio_msg)

        async def apagar_depois_de_24h(msg_esc, msg_rel):
            await asyncio.sleep(86400)
            try:
                if msg_esc:
                    await msg_esc.delete()
            except Exception as e:
                print(f"Erro ao apagar mensagem de escalação automática: {e}")
            try:
                if msg_rel:
                    await msg_rel.delete()
            except Exception as e:
                print(f"Erro ao apagar relatório automático: {e}")

        bot.loop.create_task(apagar_depois_de_24h(msg_escalacao_enviada, relatorio_msg_enviada))

    except Exception as e:
        await ctx.send(f"⚠️ Erro ao fechar lista: {e}")

TOKEN = os.environ.get("DISCORD_TOKEN")
if not TOKEN:
    print("❌ ERRO CRÍTICO: A variável DISCORD_TOKEN não foi encontrada nas variáveis de ambiente do Render!")
else:
    bot.run(TOKEN)
