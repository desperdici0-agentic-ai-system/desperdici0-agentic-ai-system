# Importação de manipulação de datas, vetorização TF-IDF, similaridade de cosseno e base de conhecimento RAG
from datetime import date  # Utilizado para extrair o dia do mês, dia da semana e mês da operação
from sklearn.feature_extraction.text import TfidfVectorizer  # Vetorizador estatístico TF-IDF (unigramas e bigramas)
from sklearn.metrics.pairwise import cosine_similarity  # Métrica de similaridade angular entre vetores TF-IDF

from src.rag.knowledge_base import _normalizar_categoria, carregar_documentos_rag  # Normalização de categoria e carregamento do corpus


def construir_query_contextual_rag(
    prod: dict,
    lote: dict,
    perturbacoes_ativas: list[str],
    data_ref: date,
    meteo: dict | None = None,
) -> str:
    # Normaliza a categoria do produto e inicia a consulta com identificação, categoria e dias até expirar
    cat_norm = _normalizar_categoria(prod.get("categoria"))
    partes = [
        f"Produto {prod.get('nome', '')} categoria {cat_norm}",
        f"validade {lote.get('dias_para_expirar', 3)} dias",
    ]

    # Se existir descrição meteorológica mapeada para o RAG, acrescenta-a à consulta
    if meteo and meteo.get("condicao_rag"):
        partes.append(meteo["condicao_rag"])

    # Adiciona contexto do ciclo salarial mensal (início do mês vs. fim do mês)
    if data_ref.day <= 10:
        partes.append("início do mês maior procura poder de compra")
    elif data_ref.day >= 22:
        partes.append("fim do mês menor procura sensibilidade ao preço")

    # Adiciona sinais de sazonalidade semanal (sexta-feira=4, sábado=5) e anual (dezembro=12, agosto=8)
    if data_ref.weekday() in (4, 5):
        partes.append("fim de semana pico de compras")
    if data_ref.month == 12:
        partes.append("época de Natal aumento de compras")
    elif data_ref.month == 8:
        partes.append("agosto férias")

    # Traduz cada perturbação operacional ativa em termos semânticos alinhados com as regras da base de conhecimento
    for p in perturbacoes_ativas:
        if "2 horas" in p:
            partes.append("menos de 2 horas para fechar a loja fecho")
        if "Clientes" in p:
            partes.append("quebra de clientes dia de chuva menor afluência")
        if "Feriado" in p:
            partes.append("feriado loja fechada amanhã urgência máxima")
        if "Stock Excedente" in p:
            partes.append("pico de stock excedente")

    # Une todas as pistas contextuais numa única string separada por vírgulas
    return ", ".join(partes)


class RecuperadorRAG:
    def __init__(self, db_path: str = "data/desperdicio.db"):
        # Carrega os documentos estáticos e históricos da base de conhecimento
        self.documentos = carregar_documentos_rag(db_path)
        # Inicializa o vetorizador TF-IDF considerando palavras isoladas (1-gramas) e pares de palavras (2-gramas)
        self.vectorizer = TfidfVectorizer(ngram_range=(1, 2))
        textos = [doc["texto"] for doc in self.documentos]
        # Ajusta o vocabulário e calcula a matriz esparsa TF-IDF de todos os documentos indexados
        self.matriz_tfidf = self.vectorizer.fit_transform(textos) if textos else None

    def recuperar_contexto(self, consulta: str, categoria: str = "", top_k: int = 2) -> list[dict]:
        # Se não existirem documentos indexados, devolve lista vazia
        if self.matriz_tfidf is None or not self.documentos:
            return []

        # Enriquecimento da consulta com a categoria normalizada e projeção no espaço vetorial TF-IDF
        cat_norm = _normalizar_categoria(categoria) if categoria else ""
        query_enriquecida = f"{cat_norm} {consulta}".strip()
        vec_query = self.vectorizer.transform([query_enriquecida])
        # Calcula a similaridade de cosseno entre a consulta e cada documento do corpus
        scores = cosine_similarity(vec_query, self.matriz_tfidf).flatten()

        # Aplica um bónus de +0.15 de relevância (limitado a 1.0) aos documentos da mesma categoria do produto
        for idx, doc in enumerate(self.documentos):
            if cat_norm and doc.get("categoria") == cat_norm:
                scores[idx] = min(1.0, float(scores[idx]) + 0.15)

        # Ordena os índices por pontuação decrescente e seleciona os top_k documentos mais relevantes
        indices_top = scores.argsort()[::-1][:top_k]
        # Filtra resultados com similaridade mínima (> 0.05) e formata a saída com id, texto e score
        return [
            {
                "id": self.documentos[i]["id"],
                "texto": self.documentos[i]["texto"],
                "score": round(float(scores[i]), 3),
            }
            for i in indices_top
            if scores[i] > 0.05
        ]