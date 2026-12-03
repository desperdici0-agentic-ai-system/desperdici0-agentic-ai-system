# Importação de bibliotecas padrão e módulos externos
import os  # Acesso a variáveis de ambiente (ex.: chave da API OpenRouter)
from datetime import date  # Manipulação de datas para referência temporal da simulação/operação
from langchain_openai import ChatOpenAI  # Cliente LLM compatível com a API OpenAI/OpenRouter
from langchain_core.messages import SystemMessage, HumanMessage  # Estruturação de mensagens de sistema e utilizador para o LLM
from src.csp.constraints import _calcular_pum, _normalizar_categoria  # Funções auxiliares de cálculo de PUM e normalização de categorias
from src.rag.retriever import construir_query_contextual_rag  # Construtor da query contextual para pesquisa no motor RAG


def _detetar_chuva_temporal(meteo: dict | None, contexto_rag: list[dict] | None = None) -> bool:
    """Deteta chuva ou temporal exclusivamente a partir dos dados meteorológicos reais/simulados."""
    # Verifica se os dados meteorológicos recebidos são um dicionário válido
    if not isinstance(meteo, dict):
        return False
    # Junta os valores dos campos descritivos da meteorologia numa única string em minúsculas
    texto = " ".join(
        str(meteo.get(k, ""))
        for k in ("condicao", "descricao", "estado", "modo", "tipo", "alerta")
    ).lower()
    # Devolve True caso seja encontrada alguma palavra-chave associada a precipitação ou tempestade
    return any(p in texto for p in ("chuva", "temporal", "aguaceiro", "trovoada", "rain", "storm"))


def agente_controlo_inventario(state: dict) -> dict:
    """
    Agente autónomo de Controlo de Inventário alimentado por LangChain, OpenRouter e RAG.
    """
    # Obtém os dicionários do lote atual e do produto a partir do estado partilhado
    lote = state.get("lote_atual", {})
    produto = state.get("produto_catalogo", {})

    # Caso o produto não venha diretamente no estado, procura-o no catálogo geral pelo respetivo produto_id
    if not produto and lote:
        catalogo = state.get("catalogo_produtos", [])
        produto = next(
            (p for p in catalogo if p.get("produto_id") == lote.get("produto_id")),
            {}
        )

    # Extração e normalização dos metadados do produto
    nome = produto.get("nome", "Produto Desconhecido")  # Designação comercial do artigo
    categoria = _normalizar_categoria(produto.get("categoria", "geral"))  # Categoria normalizada do artigo
    unidade = produto.get("unidade_medida", "un")  # Unidade de venda/medida (ex.: kg, un, L)
    pvp = float(produto.get("pvp", 0.0))  # Preço de Venda ao Público atual
    pum_str = _calcular_pum(pvp, produto)  # Preço por Unidade de Medida (requisito legal de rotulagem)
    desconto_campanha = float(produto.get("desconto_campanha", 0.0))  # Percentagem de desconto promocional já em vigor
    vendas_medias = float(produto.get("vendas_medias_diarias", 0.0))  # Procura média diária esperada
    conservacao = produto.get("conservacao", "N/A")  # Regime térmico/conservação (ex.: ambiente, refrigerado)

    # Extração dos dados específicos do lote em análise
    lote_id = lote.get("lote_id", "N/A")  # Identificador único do lote
    quantidade = float(lote.get("quantidade_disponivel", 0.0))  # Quantidade atual em stock neste lote
    data_entrada = lote.get("data_entrada", "N/A")  # Data em que o lote deu entrada na loja
    data_validade = lote.get("data_validade", "N/A")  # Data de expiração do lote
    dias_restantes = int(lote.get("dias_para_expirar", 3))  # Dias restantes até à data de validade
    codigo_gs1 = lote.get("codigo_gs1_raw", "N/A")  # Leitura bruta do código 2D GS1 DataMatrix
    estado_lote = lote.get("estado", "ativo")  # Estado operacional atual do lote

    # Extração das condições ambientais e temporais do estado
    meteo = state.get("meteorologia")  # Dados meteorológicos do dia
    data_ref = state.get("data_referencia", date.today())  # Data de referência da operação/simulação
    data_hoje = data_ref.isoformat()  # Data formatada no padrão ISO (AAAA-MM-DD)
    perturbacoes = state.get("perturbacoes_ativas", [])  # Lista de choques/perturbações ativas no dia

    # Consulta RAG contextual para recuperar regras de negócio e registos históricos relevantes
    rag = state.get("rag_retriever")
    contexto_rag = state.get("contexto_rag", [])
    # Só executa a pesquisa TF-IDF se o retriever existir e ainda não houver contexto carregado
    if rag and not contexto_rag:
        query_rag = construir_query_contextual_rag(produto, lote, perturbacoes, data_ref, meteo)
        contexto_rag = rag.recuperar_contexto(query_rag, categoria=categoria, top_k=3)

    # Avalia se o estado do tempo indica chuva ou temporal
    chuva_temporal = _detetar_chuva_temporal(meteo)

    # Formata os documentos recuperados pelo RAG numa lista legível para incluir no prompt do LLM
    bloco_rag = (
        "\n".join(f"- [{c['id']}] {c['texto']}" for c in contexto_rag)
        if contexto_rag
        else "Sem regras sazonais ou históricas adicionais."
    )

    # Cálculo das métricas operacionais de cobertura e risco de quebra
    dias_cobertura_stock = round(quantidade / max(0.1, vendas_medias), 1)  # Dias necessários para escoar o stock ao ritmo médio
    excesso_estimado = max(0.0, round(quantidade - (vendas_medias * max(0, dias_restantes)), 2))  # Stock previsto que não será vendido até expirar
    risco_critico = dias_restantes <= 1 or dias_cobertura_stock > dias_restantes  # Flag de alerta quando a validade é <= 1 dia ou a cobertura ultrapassa a validade

    # Obtém a chave de autenticação para a API OpenRouter
    api_key = os.environ.get("OPENROUTER_API_KEY")

    # Se existir chave API, invoca o LLM para gerar um parecer técnico contextualizado
    if api_key:
        try:
            # Inicializa o modelo DeepSeek via OpenRouter com temperatura baixa (0.3) para maior consistência
            llm = ChatOpenAI(
                model="deepseek/deepseek-chat",
                openai_api_key=api_key,
                openai_api_base="https://openrouter.ai/api/v1",
                temperature=0.3
            )

            # Constrói o prompt com todos os indicadores do lote e o contexto recuperado via RAG
            prompt = f"""
És o Agente de Controlo de Inventário de uma superfície comercial.
Analisa o seguinte lote lido via código 2D GS1 DataMatrix na data de hoje ({data_hoje}):

- Artigo: {nome} (Categoria: {categoria} | Conservação: {conservacao})
- Lote ID: {lote_id} (Estado: {estado_lote}) | Código GS1: {codigo_gs1}
- Preço de catálogo: {pvp:.2f} €/{unidade} (PUM legal: {pum_str} | Desconto campanha ativo: {desconto_campanha * 100:.0f}%)
- Stock atual do lote: {quantidade} {unidade} (Entrada em loja: {data_entrada})
- Data de validade: {data_validade} (Faltam {dias_restantes} dia(s))
- Procura média efetiva: {vendas_medias} {unidade}/dia
- Cobertura de stock atual: {dias_cobertura_stock} dias (Excesso previsto ao ritmo atual: {excesso_estimado} {unidade})

### Contexto Histórico e Sazonal Recuperado (RAG):
{bloco_rag}

Avalia o risco de desperdício deste lote específico considerando o contexto RAG e emite um parecer técnico curto (máximo 2 frases) para os agentes de Logística e Pricing.
"""
            # Executa a chamada ao modelo de linguagem com papel de sistema e mensagem do utilizador
            resposta = llm.invoke([
                SystemMessage(content="Aja estritamente como um agente de inventário autónomo, objetivo e orientado a métricas."),
                HumanMessage(content=prompt)
            ]).content

            # Retorna o dicionário de atualização do estado com o parecer do LLM e as métricas calculadas
            return {
                "parecer_inventario": resposta,
                "risco_critico": risco_critico,
                "excesso_estimado": excesso_estimado,
                "dias_cobertura_stock": dias_cobertura_stock,
                "pum_inicial": pum_str,
                "contexto_rag": contexto_rag,
                "chuva_temporal": chuva_temporal,
            }
        except Exception:
            # Em caso de erro de rede/API, ignora a exceção e segue para o fallback determinístico
            pass

    # Fallback determinístico local: gera um parecer técnico objetivo sem depender de chamadas externas
    parecer = (
        f"Análise local ({data_hoje}): Lote {lote_id} de {nome} com {quantidade} {unidade} "
        f"(validade {data_validade}, {dias_restantes}d restantes, PUM {pum_str}). "
        f"Excesso previsto: {excesso_estimado} {unidade}. Risco crítico: {risco_critico}."
    )
    # Retorna o estado atualizado com o parecer gerado localmente
    return {
        "parecer_inventario": parecer,
        "risco_critico": risco_critico,
        "excesso_estimado": excesso_estimado,
        "dias_cobertura_stock": dias_cobertura_stock,
        "pum_inicial": pum_str,
        "contexto_rag": contexto_rag,
        "chuva_temporal": chuva_temporal,
    }