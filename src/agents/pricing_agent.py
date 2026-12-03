# Importação de bibliotecas padrão, validação de dados e módulos internos
import math  # Operações matemáticas (arredondamento por defeito com math.floor)
import os  # Acesso a variáveis de ambiente (OPENROUTER_API_KEY)
from pydantic import BaseModel, Field  # Definição de esquema estruturado para a resposta do LLM
from langchain_openai import ChatOpenAI  # Cliente LLM compatível com OpenRouter
from langchain_core.messages import SystemMessage, HumanMessage  # Estruturação de mensagens para o LLM
from src.agents.inventory_agent import _detetar_chuva_temporal  # Reutiliza o detetor de chuva/temporal
from src.csp.constraints import CATEGORIAS_PADARIA_PASTELARIA, _normalizar_categoria  # Constantes e normalização de categorias


# Esquema Pydantic para estruturar e validar a decisão de desconto devolvida pelo LLM
class DecisaoPricing(BaseModel):
    desconto_proposto: float = Field(
        description="Percentagem de desconto entre 0.0 e 0.70 (ex.: 0.35 para 35%)."
    )
    raciocinio_pricing: str = Field(
        description="Justificação económica e de procura curta (máximo 2 frases)."
    )


def _calcular_teto_financeiro(
    pvp: float,
    custo: float,
    margem_minima: float,
    custo_descarte: float,
    dias: int,
) -> tuple[float, float]:
    """Devolve (teto_financeiro, preco_piso) alinhados com a Regra 8 do CSP."""
    # Se o PVP for inválido ou o lote já tiver expirado, não permite desconto
    if pvp <= 0 or dias <= 0:
        return 0.0, 0.0

    # Se faltar mais de 1 dia e houver custo de aquisição conhecido, garante a margem mínima exigida
    if dias > 1 and custo > 0:
        preco_piso = round(custo * (1.0 + margem_minima), 2)
        teto_fin = math.floor((1.0 - (preco_piso / pvp)) * 100) / 100.0
    else:
        # No último dia (dias == 1), permite vender abaixo do custo até ao piso de descarte ou 15% do PVP
        preco_piso = round(max(custo_descarte, pvp * 0.15), 2)
        teto_fin = math.floor((1.0 - (preco_piso / pvp)) * 100) / 100.0

    # Garante que o teto financeiro nunca seja negativo
    return max(0.0, teto_fin), preco_piso


def _otimizar_desconto_curva(
    quantidade: float,
    vendas_medias: float,
    dias: int,
    elasticidade: float,
    pvp: float,
    custo: float,
    custo_descarte: float,
    desconto_campanha: float,
    teto_efetivo: float,
) -> float:
    """
    Pesquisa discreta (2.4.2 Search in Complex Environments) sobre a grelha [0.00..teto_efetivo]
    para maximizar a receita líquida esperada considerando elasticidade-preço e custo de descarte.
    """
    # Validação inicial: sem PVP, dias úteis ou stock, o desconto ótimo é 0%
    if pvp <= 0 or dias <= 0 or quantidade <= 0:
        return 0.0

    melhor_desc = 0.0  # Melhor percentagem de desconto encontrada
    melhor_utilidade = -1e12  # Melhor valor de utilidade líquida (receita - penalização de sobra)
    # Se já existir campanha ativa, qualquer desconto adicional tem de ser pelo menos +5% acima da campanha
    min_com_campanha = round(desconto_campanha + 0.05, 2) if desconto_campanha > 0 else 0.0

    # Percorre todos os pontos percentuais inteiros de 0% até ao teto_efetivo (grelha discreta de 1% em 1%)
    passos = int(round(teto_efetivo * 100)) + 1
    for i in range(passos):
        d = round(i / 100.0, 2)
        # Ignora descontos positivos que fiquem abaixo do patamar mínimo exigido sobre a campanha ativa
        if desconto_campanha > 0 and 0 < d < min_com_campanha - 1e-9:
            continue

        # Calcula o desconto efetivo aplicado ao cliente e a procura estimada via elasticidade-preço
        desc_efetivo = max(d, desconto_campanha)
        procura_prevista = vendas_medias * max(1, dias) * (1.0 + desc_efetivo * max(0.2, elasticidade))
        vendidas = min(quantidade, procura_prevista)  # Unidades efetivamente vendidas (limitadas ao stock)
        sobra = max(0.0, quantidade - vendidas)  # Unidades que sobram e viram desperdício

        # Calcula a receita obtida, o custo das perdas/descarte e a utilidade líquida resultante
        preco_un = pvp * (1.0 - desc_efetivo)
        receita = vendidas * preco_un
        penalizacao_sobra = sobra * (custo + custo_descarte)
        utilidade = receita - penalizacao_sobra

        # Atualiza o ótimo caso esta percentagem produza uma utilidade estritamente superior
        if utilidade > melhor_utilidade + 1e-6:
            melhor_utilidade = utilidade
            melhor_desc = d

    return melhor_desc


def agente_dynamic_pricing(state: dict) -> dict:
    """
    Agente autónomo de Dynamic Pricing alinhado com o CSP e com o contexto RAG.
    """
    # Extração dos dados do lote, produto, destino logístico e contexto externo
    lote = state.get("lote_atual", {})
    produto = state.get("produto_catalogo", {})
    destino = state.get("destino_proposto", "prateleira_desconto")  # Destino definido pelo agente de logística
    fecho_loja_2h = bool(state.get("fecho_loja_2h", False))  # Flag de proximidade do fecho da loja (<= 2h)
    perturbacoes = state.get("perturbacoes_ativas", [])  # Perturbações ativas no dia
    quebra_clientes = "Quebra Repentina de Clientes (-50% Procura)" in perturbacoes
    feriado_amanha = "Feriado / Loja Fechada Amanhã (Urgência Máxima)" in perturbacoes
    contexto_rag = state.get("contexto_rag", [])  # Documentos recuperados pelo RAG
    meteo = state.get("meteorologia")  # Dados meteorológicos

    # Extração dos parâmetros económicos e comerciais do produto
    nome = produto.get("nome", "Produto")
    categoria = _normalizar_categoria(produto.get("categoria", "geral"))
    pvp = float(produto.get("pvp", 0.0))  # Preço de Venda ao Público
    custo = float(produto.get("custo_aquisicao", 0.0))  # Custo unitário de aquisição
    margem_minima = float(produto.get("margem_minima_pct", 0.05))  # Margem mínima obrigatória (padrão 5%)
    custo_descarte = float(produto.get("custo_descarte", 0.0))  # Custo unitário associado ao descarte
    desconto_campanha = float(produto.get("desconto_campanha", 0.0))  # Desconto promocional já ativo
    elasticidade = float(produto.get("elasticidade_preco", 1.2))  # Elasticidade-preço da procura
    vendas_medias = float(produto.get("vendas_medias_diarias", 0.0))  # Vendas médias diárias

    # Extração das quantidades e prazos do lote
    quantidade = float(lote.get("quantidade_disponivel", 0.0))
    dias = int(lote.get("dias_para_expirar", 3))
    excesso = float(state.get("excesso_estimado", 0.0))

    # Se o lote expirou ou vai para canais fora de venda ao público, define desconto 0%
    if dias <= 0 or destino in ["doacao_externa", "cozinha_interna", "racao_animal", "descarte_obrigatorio"]:
        return {
            "desconto_proposto": 0.0,
            "raciocinio_pricing": (
                f"Destino '{destino}' sem etiqueta ESL de venda ao público; desconto definido em 0%."
            ),
        }

    # Verifica se há chuva ou temporal ativo
    chuva_temporal = _detetar_chuva_temporal(meteo)

    # Cálculo do teto máximo de desconto permitido por categoria e condições meteorológicas
    teto_categoria = 0.70  # Teto global máximo de 70%
    if categoria == "laticinios" and dias <= 1:
        # Laticínios no último dia têm teto máximo de 50%
        teto_categoria = min(teto_categoria, 0.50)
    if chuva_temporal and not fecho_loja_2h and not quebra_clientes:
        # Em dia de chuva/temporal (sem fecho iminente nem quebra extrema), limita o desconto progressivo (30% a 2d, 45% a 1d)
        teto_meteo = 0.30 if dias == 2 else (0.45 if dias <= 1 else 0.70)
        teto_categoria = min(teto_categoria, teto_meteo)

    # Calcula o teto financeiro e o preço piso com base nas margens e custos
    teto_financeiro, preco_piso = _calcular_teto_financeiro(
        pvp=pvp,
        custo=custo,
        margem_minima=margem_minima,
        custo_descarte=custo_descarte,
        dias=dias,
    )
    # O teto efetivo é o menor valor entre o limite de categoria/meteo e o limite financeiro
    teto_efetivo = min(teto_categoria, teto_financeiro)
    # Desconto mínimo necessário caso já exista uma campanha ativa (+5% acima da campanha)
    min_com_campanha = round(desconto_campanha + 0.05, 2) if desconto_campanha > 0 else 0.0

    # Se a campanha ativa já iguala ou ultrapassa o teto permitido, mantém apenas o preço de campanha
    if desconto_campanha > 0 and teto_efetivo + 1e-9 < min_com_campanha:
        return {
            "desconto_proposto": 0.0,
            "raciocinio_pricing": (
                f"Campanha ativa ({int(desconto_campanha * 100)}%) já atinge o teto permitido "
                f"({int(teto_efetivo * 100)}%); mantido preço de campanha sem desconto extra de validade."
            ),
        }

    # Política dedicada de descontos fixos/escalonados para Padaria e Pastelaria
    if categoria in CATEGORIAS_PADARIA_PASTELARIA:
        if destino == "sacos_surpresa" or fecho_loja_2h:
            desc_padaria = 0.45  # 45% para Sacos Surpresa ou a <= 2h do fecho
        elif dias == 1:
            desc_padaria = 0.25  # 25% no último dia em horário normal
        else:
            desc_padaria = 0.0  # Sem desconto nos restantes casos

        # Garante conformidade do desconto de padaria com campanhas ativas e tetos efetivos
        if desc_padaria > 0:
            if desconto_campanha > 0:
                desc_padaria = max(desc_padaria, min_com_campanha)
            if desc_padaria > teto_efetivo + 1e-9:
                desc_padaria = 0.0 if desconto_campanha > 0 else teto_efetivo

        return {
            "desconto_proposto": round(desc_padaria, 2),
            "raciocinio_pricing": (
                f"Política de {categoria} ({dias}d, destino={destino}, fecho_2h={fecho_loja_2h}): "
                f"desconto ESL de {int(desc_padaria * 100)}%."
            ),
        }

    # Se não há excesso previsto, faltam mais de 2 dias e não está perto do fecho, mantém preço normal
    if excesso <= 0 and dias > 2 and not fecho_loja_2h:
        return {
            "desconto_proposto": 0.0,
            "raciocinio_pricing": (
                f"Rotação natural absorve o stock ({dias}d restantes sem excesso previsto); "
                "mantido preço de catálogo/campanha."
            ),
        }

    # Ajusta os dias úteis de venda caso haja feriado/loja fechada no dia seguinte
    dias_venda_efetivos = 1 if (feriado_amanha and dias == 2) else max(1, dias)

    # Ajusta a procura média diária com base nas regras sazonais recuperadas pelo RAG
    ids_rag = " ".join(c.get("id", "") for c in contexto_rag).lower()
    fator_rag = 1.0
    notas_rag = []
    if "início do mês" in ids_rag or "pico de fim de semana" in ids_rag:
     # Aumenta a procura prevista em 10% em períodos de maior afluência
     fator_rag *= 1.10
     notas_rag.append("maior procura sazonal (+10%)")
    if "fim do mês" in ids_rag or "férias de agosto" in ids_rag:
     # Reduz a procura prevista em 10% em períodos de menor fluxo
     fator_rag *= 0.90
     notas_rag.append("menor procura sazonal (-10%)")
    vendas_efetivas_rag = round(vendas_medias * fator_rag, 2)

    # Calcula o desconto ótimo analítico através da pesquisa discreta na curva de utilidade
    desc_otimo = _otimizar_desconto_curva(
     quantidade=quantidade,
     vendas_medias=vendas_efetivas_rag,
     dias=dias_venda_efetivos,
     elasticidade=elasticidade,
     pvp=pvp,
     custo=custo,
     custo_descarte=custo_descarte,
     desconto_campanha=desconto_campanha,
     teto_efetivo=teto_efetivo,
    )

    # Se a API estiver disponível e existir excesso de stock, refina a decisão com o LLM
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if api_key and excesso > 0:
        try:
            # Inicializa o LLM com saída estruturada garantida pelo esquema DecisaoPricing
            llm = ChatOpenAI(
                model="deepseek/deepseek-chat",
                openai_api_key=api_key,
                openai_api_base="https://openrouter.ai/api/v1",
                temperature=0.1,
            ).with_structured_output(DecisaoPricing)

            # Formata os documentos recuperados pelo RAG para incluir no prompt
            bloco_rag = (
                "\n".join(f"- [{c['id']}] {c['texto']}" for c in contexto_rag)
                if contexto_rag
                else "Sem contexto RAG adicional."
            )

            # Define a regra específica de intervalo de desconto caso exista campanha ativa
            regra_campanha = (
                f"- Como há campanha ativa ({desconto_campanha * 100:.0f}%), devolve 0.0 ou um valor entre "
                f"{min_com_campanha:.2f} e {teto_efetivo:.2f}."
                if desconto_campanha > 0
                else f"- Devolve desconto_proposto entre 0.0 e {teto_efetivo:.2f}."
            )

            # Constrói o prompt com sugestão analítica base, limites financeiros e contexto RAG
            prompt = f"""
És o Agente de Dynamic Pricing de uma superfície comercial. Define o desconto ESL para este lote:
- Artigo: {nome} (Categoria: {categoria}) | PVP: {pvp:.2f}€ | Campanha ativa: {desconto_campanha * 100:.0f}%
- Stock: {quantidade} | Validade: {dias} dia(s) | Excesso estimado: {excesso}
- Elasticidade-preço: {elasticidade} | Sugestão analítica base: {desc_otimo * 100:.0f}%
- Teto máximo permitido (categoria + margem/piso {preco_piso:.2f}€): {teto_efetivo * 100:.0f}%

### Contexto Histórico e Sazonal (RAG):
{bloco_rag}

Regras obrigatórias:
{regra_campanha}
"""
            # Invoca o modelo de linguagem para obter a decisão final de pricing
            decisao: DecisaoPricing = llm.invoke([
                SystemMessage(content="Define descontos ótimos cumprindo estritamente os tetos e pisos financeiros."),
                HumanMessage(content=prompt),
            ])
            # Garante por pós-processamento (clamping) que o LLM nunca viola o teto efetivo nem o piso de campanha
            desc_llm = max(0.0, min(teto_efetivo, round(float(decisao.desconto_proposto), 2)))
            if desconto_campanha > 0 and 0 < desc_llm < min_com_campanha:
                desc_llm = min_com_campanha
            return {
                "desconto_proposto": desc_llm,
                "raciocinio_pricing": decisao.raciocinio_pricing,
            }
        except Exception:
            # Em caso de erro na API, ignora e usa o desconto ótimo calculado analiticamente
            pass

    # Fallback determinístico: devolve o desconto ótimo calculado pela curva de elasticidade
    sufixo_rag = f" | Contexto RAG: {', '.join(notas_rag)}." if notas_rag else "."
    return {
        "desconto_proposto": desc_otimo,
        "raciocinio_pricing": (
             f"Otimização por elasticidade ({elasticidade}) e cobertura ({dias_venda_efetivos}d úteis): "
            f"desconto ESL de {int(desc_otimo * 100)}% (teto {int(teto_efetivo * 100)}%){sufixo_rag}"
        ),
    }