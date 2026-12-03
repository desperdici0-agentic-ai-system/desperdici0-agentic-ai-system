# Importação das regras e funções auxiliares de restrições operacionais (CSP)
from src.csp.constraints import (
    CATEGORIAS_PADARIA_PASTELARIA,  # Conjunto de categorias pertencentes a padaria e pastelaria
    _normalizar_categoria,  # Normalização textual do nome da categoria
    eh_elegivel_saco_padaria,  # Verifica se o lote entra na quota de Sacos Surpresa
    eh_padaria_elegivel_racao,  # Verifica se o produto de padaria cumpre requisitos para ração animal
)
import os  # Acesso a variáveis de ambiente (OPENROUTER_API_KEY)
from pydantic import BaseModel, Field  # Definição de esquemas estruturados para validação da saída do LLM
from langchain_openai import ChatOpenAI  # Cliente LLM compatível com OpenRouter
from langchain_core.messages import SystemMessage, HumanMessage  # Mensagens estruturadas para o modelo
# Reimportação de constantes/funções de restrições do módulo CSP
from src.csp.constraints import (
    CATEGORIAS_PADARIA_PASTELARIA,
    _normalizar_categoria,
    eh_elegivel_saco_padaria,
)


# Modelo Pydantic que força o LLM a responder num formato estruturado e validado
class DecisaoLogistica(BaseModel):
    destino_proposto: str = Field(
        description=(
            "Um de: 'prateleira_desconto', 'sacos_surpresa', 'cozinha_interna', "
            "'doacao_externa', 'racao_animal'."
        )
    )
    razao_logistica: str = Field(
        description="Justificação operacional curta (máximo 2 frases)."
    )


def agente_logistica_doacao(state: dict) -> dict:
    # Extração dos dados do lote, produto e contexto operacional a partir do estado
    lote = state.get("lote_atual", {})
    produto = state.get("produto_catalogo", {})
    fecho_loja_2h = bool(state.get("fecho_loja_2h", False))  # Indica se faltam <= 2 horas para o fecho da loja
    perturbacoes = state.get("perturbacoes_ativas", [])  # Lista de perturbações ativas no cenário
    quebra_clientes = "Quebra Repentina de Clientes (-50% Procura)" in perturbacoes  # Flag de quebra abrupta de procura
    feriado_amanha = "Feriado / Loja Fechada Amanhã (Urgência Máxima)" in perturbacoes  # Flag de encerramento no dia seguinte
    contexto_rag = state.get("contexto_rag", [])  # Documentos recuperados pelo motor RAG

    # Extração dos atributos do produto e métricas calculadas pelo agente de inventário
    nome = produto.get("nome", "Produto")  # Nome do produto
    categoria = _normalizar_categoria(produto.get("categoria", "geral"))  # Categoria normalizada
    tipo_validade = (produto.get("tipo_validade") or "consumir_ate").lower()  # Tipo de data ('consumir_ate' ou 'preferencia_antes')
    unidade = produto.get("unidade_medida", "un")  # Unidade de medida
    vendas_medias = float(produto.get("vendas_medias_diarias", 0.0))  # Vendas médias diárias
    quantidade = float(lote.get("quantidade_disponivel", 0.0))  # Stock disponível no lote
    dias = int(lote.get("dias_para_expirar", 3))  # Dias até expirar
    excesso = float(state.get("excesso_estimado", 0.0))  # Excesso estimado pelo agente de inventário
    cobertura = float(state.get("dias_cobertura_stock", 1.0))  # Dias de cobertura de stock
    parecer_inv = state.get("parecer_inventario", "")  # Parecer técnico emitido pelo inventário

    # Bloco de decisão obrigatória para lotes já expirados (dias <= 0)
    if dias <= 0:
     # Pão simples sem ingredientes proibidos segue para valorização em ração animal
     if eh_padaria_elegivel_racao(produto):
         return {
             "destino_proposto": "racao_animal",
             "razao_logistica": (
                 "Pão simples elegível em fim de vida útil encaminhado a 100% para "
                 "transformação em farinha para ração animal."
             ),
         }
     # Restantes artigos de padaria/pastelaria com ingredientes proibidos (chocolate, gorduras, etc.) vão para descarte
     if categoria in CATEGORIAS_PADARIA_PASTELARIA:
         return {
             "destino_proposto": "descarte_obrigatorio",
             "razao_logistica": (
                 "Artigo de padaria/pastelaria excluído de ração animal por composição "
                 "(gorduras, chocolate, carne, alho ou frutos secos); encaminhado para descarte."
             ),
         }
     # Produtos com data de durabilidade mínima ('preferencia_antes') ainda podem ser doados externamente
     if tipo_validade == "preferencia_antes":
         return {
             "destino_proposto": "doacao_externa",
             "razao_logistica": (
                 "Artigo com data de durabilidade mínima ('Consumir de preferência antes de') "
                 "retirado de venda e encaminhado para doação externa."
             ),
         }
     # Qualquer outro produto expirado com data limite ('consumir_ate') tem descarte obrigatório por segurança alimentar
     return {
         "destino_proposto": "descarte_obrigatorio",
         "razao_logistica": "Lote expirado ('Consumir até'); retirada imediata obrigatória.",
     }

    # Regras específicas para a categoria de Padaria e Pastelaria (antes de expirar)
    if categoria in CATEGORIAS_PADARIA_PASTELARIA:
        lote_id = lote.get("lote_id", "")
        # Aumenta a quota de Sacos Surpresa de 35% para 50% se estiver perto do fecho ou houver quebra de clientes
        quota_sacos = 0.50 if (fecho_loja_2h or quebra_clientes) else 0.35
        elegivel_saco = eh_elegivel_saco_padaria(lote_id, quota_fracao=quota_sacos)

        # Caso 1: Falta 1 dia para expirar e estamos a <= 2h do fecho da loja
        if dias == 1 and fecho_loja_2h and quantidade > 0:
            if elegivel_saco:
                return {
                    "destino_proposto": "sacos_surpresa",
                    "razao_logistica": (
                        f"A <= 2h do fecho: fração prioritária ({int(quota_sacos * 100)}%) de "
                        f"{categoria} ({quantidade} {unidade}, 1d) alocada a Sacos Surpresa."
                    ),
                }
            return {
                "destino_proposto": "prateleira_desconto",
                "razao_logistica": (
                    f"A <= 2h do fecho: {categoria} ({quantidade} {unidade}, 1d) em prateleira com "
                    "desconto de fim de dia antes da valorização em ração animal."
                ),
            }

        # Caso 2: Falta 1 dia para expirar durante o horário normal (mais de 2h antes do fecho)
        if dias == 1 and not fecho_loja_2h and quantidade > 0:
            if elegivel_saco:
                return {
                    "destino_proposto": "sacos_surpresa",
                    "razao_logistica": (
                        f"Excedente de {categoria} ({quantidade} {unidade}, 1d) alocado à pool de "
                        f"Sacos Surpresa (quota dinâmica de {int(quota_sacos * 100)}%)."
                    ),
                }
            return {
                "destino_proposto": "prateleira_desconto",
                "razao_logistica": (
                    f"Excedente de {categoria} ({quantidade} {unidade}, 1d) mantido em prateleira com "
                    "desconto ESL progressivo para escoamento direto."
                ),
            }

        # Caso 3: Faltam 2 dias para expirar, mas estamos perto do fecho — alocação preventiva para Sacos Surpresa
        if dias == 2 and fecho_loja_2h and quantidade > 0 and elegivel_saco:
            return {
                "destino_proposto": "sacos_surpresa",
                "razao_logistica": (
                    f"A <= 2h do fecho: fração ({int(quota_sacos * 100)}%) de {categoria} "
                    f"({quantidade} {unidade}, 2d) alocada preventivamente a Sacos Surpresa."
                ),
            }

        # Caso padrão para padaria/pastelaria: mantém em prateleira com etiqueta eletrónica (ESL)
        return {
            "destino_proposto": "prateleira_desconto",
            "razao_logistica": "Padaria/pastelaria mantida em prateleira para escoamento com etiqueta ESL.",
        }

    # Capacidade estimada de escoamento em prateleira já contando com desconto ESL (ex.: 35%)
    elasticidade = float(produto.get("elasticidade_preco", 1.2))  # Sensibilidade da procura ao desconto
    desc_ref_esl = 0.35 if dias <= 2 else 0.25  # Desconto de referência estimado conforme urgência
    # Se amanhã é feriado (loja fechada) e faltam 2 dias, só resta 1 dia útil de venda
    dias_venda_efetivos = 1 if (feriado_amanha and dias == 2) else max(1, dias)
    # Calcula a procura total esperada aplicando o efeito do desconto ESL e da elasticidade
    procura_com_desconto = vendas_medias * (1.0 + desc_ref_esl * elasticidade) * dias_venda_efetivos
    # Rácio entre o stock disponível e a procura estimada com desconto (> 1 indica que vai sobrar produto)
    racio_excesso_real = quantidade / max(0.1, procura_com_desconto)

    # 1. Último dia de carne/pescado sem escoamento previsto -> Cozinha Interna
    if categoria in ["pescado", "carne"] and dias <= 1 and (racio_excesso_real > 1.05 or fecho_loja_2h):
        return {
            "destino_proposto": "cozinha_interna",
            "razao_logistica": (
                f"Último dia de vida útil ('Consumir até') em {categoria} com stock acima da venda prevista "
                f"mesmo com desconto ({quantidade} {unidade} vs. {procura_com_desconto:.1f} {unidade}); "
                "encaminhado para cozinha interna."
            ),
        }

    # 2. Doação externa IPSS apenas na última janela elegível (dias == 2) e perante excedente real
    fator_doacao_critica = 1.25 if categoria in ["laticinios", "charcutaria", "pescado", "carne", "fruta"] else 1.50
    if excesso > 0 and dias == 2 and racio_excesso_real > fator_doacao_critica:
        return {
            "destino_proposto": "doacao_externa",
            "razao_logistica": (
                f"Excedente severo a 48h da validade ({quantidade} {unidade} vs. procura com ESL "
                f"{procura_com_desconto:.1f} {unidade}); encaminhado para doação IPSS."
            ),
        }

    # Consulta ao LLM apenas em casos limítrofes com excesso relevante e validade curta (<= 2 dias)
    api_key = os.environ.get("OPENROUTER_API_KEY")
    if api_key and excesso > 0 and dias <= 2 and racio_excesso_real > 1.4:
        try:
            # Inicializa o modelo com saída estruturada garantida pelo esquema DecisaoLogistica
            llm = ChatOpenAI(
                model="deepseek/deepseek-chat",
                openai_api_key=api_key,
                openai_api_base="https://openrouter.ai/api/v1",
                temperature=0.1,
            ).with_structured_output(DecisaoLogistica)

            # Formata os documentos recuperados pelo RAG para o prompt
            bloco_rag = (
                "\n".join(f"- [{c['id']}] {c['texto']}" for c in contexto_rag)
                if contexto_rag
                else "Sem contexto RAG adicional."
            )

            # Prompt com métricas do lote, contexto RAG e restrições rígidas de negócio
            prompt = f"""
És o Agente de Logística de uma superfície comercial. Define o destino deste lote:
- Artigo: {nome} (Categoria: {categoria}) | Stock: {quantidade} {unidade} | Validade: {dias} dia(s)
- Procura prevista com desconto ESL: {procura_com_desconto:.1f} {unidade} | Parecer Inventário: {parecer_inv}

### Contexto Histórico e Sazonal (RAG):
{bloco_rag}

Regras obrigatórias:
- Prioriza SEMPRE 'prateleira_desconto' para maximizar receita; só uses 'doacao_externa' em último recurso quando o stock exceder muito a procura com desconto.
- Nunca escolhas 'sacos_surpresa' para categorias diferentes de 'padaria' ou 'pastelaria'.
- Nunca escolhas 'doacao_externa' para artigos 'Consumir até' com validade < 2 dias.
- Nunca escolhas 'racao_animal' para categorias diferentes de 'padaria' ou 'pastelaria'.
- Para 'carne' ou 'pescado' com validade <= 1 dia sem escoamento previsto, usa 'cozinha_interna'.
"""
            # Invoca o modelo e obtém o objeto tipado DecisaoLogistica
            decisao: DecisaoLogistica = llm.invoke([
                SystemMessage(content="Responde de forma objetiva seguindo as regras operacionais de retalho."),
                HumanMessage(content=prompt),
            ])
            return {
                "destino_proposto": decisao.destino_proposto,
                "razao_logistica": decisao.razao_logistica,
            }
        except Exception:
            # Em caso de falha na chamada ao LLM, segue para a decisão padrão em prateleira
            pass

    # Decisão padrão (fallback): manter em prateleira para venda com etiqueta eletrónica ESL
    return {
        "destino_proposto": "prateleira_desconto",
        "razao_logistica": f"Mantido em prateleira ({dias}d restantes) para escoamento via etiqueta eletrónica ESL.",
    }