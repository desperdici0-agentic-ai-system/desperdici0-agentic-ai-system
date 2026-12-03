# Biblioteca HTTP utilizada para consultar a API pública de meteorologia Open-Meteo
import requests


def obter_meteorologia_atual(
    latitude: float = 40.2033,
    longitude: float = -8.4103,
    modo_override: str = "Automático (Tempo Real - Coimbra)",
) -> dict:
    """
    Obtém temperatura e precipitação em tempo real via Open-Meteo (sem API key)
    ou aplica uma condição meteorológica simulada para demonstração.
    """
    # 1.º Caso: Condição meteorológica forçada manualmente pelo utilizador (Chuva Intensa / Temporal)
    if modo_override == "Simular: Chuva Intensa / Temporal":
        return {
            "fonte": "Simulação Manual",
            "descricao": "Chuva intensa (14,5 mm/h)",
            "temperatura": 13.0,
            "precipitacao": 14.5,
            "condicao_rag": "dia de chuva intensa temporal menor afluência quebra de clientes",
            "fator_procura": 0.70,  # Reduz procura espontânea em 30%
        }
    # 2.º Caso: Condição meteorológica forçada manualmente pelo utilizador (Céu Limpo / Normal)
    if modo_override == "Simular: Céu Limpo / Normal":
        return {
            "fonte": "Simulação Manual",
            "descricao": "Céu limpo / normal (18,0 °C)",
            "temperatura": 18.0,
            "precipitacao": 0.0,
            "condicao_rag": "tempo seco operação normal",
            "fator_procura": 1.0,
        }

    # 3.º Caso: Consulta em tempo real às coordenadas de Coimbra (40.2033, -8.4103) via Open-Meteo
    try:
        resp = requests.get(
            "https://api.open-meteo.com/v1/forecast",
            params={
                "latitude": latitude,
                "longitude": longitude,
                "current": "temperature_2m,precipitation,rain,weather_code",
                "timezone": "Europe/Lisbon",
            },
            timeout=3,
        )
        resp.raise_for_status()
        atual = resp.json().get("current", {})
        temp = float(atual.get("temperature_2m", 16.0))
        precip = float(atual.get("precipitation", 0.0))
        wmo = int(atual.get("weather_code", 0))

        # Códigos WMO >= 51 correspondem a chuvisco, chuva, aguaceiros ou trovoada
        esta_a_chover = precip > 0.2 or wmo >= 51
        esta_calor = temp >= 28.0

        # Classifica o estado meteorológico e devolve o fator multiplicativo de procura e a pista semântica RAG
        if esta_a_chover:
            return {
                "fonte": "Open-Meteo (Tempo Real)",
                "descricao": f"Chuva ({temp:.1f} °C | {precip:.1f} mm)",
                "temperatura": temp,
                "precipitacao": precip,
                "condicao_rag": "dia de chuva menor afluência quebra de clientes",
                "fator_procura": 0.75,
            }
        if esta_calor:
            return {
                "fonte": "Open-Meteo (Tempo Real)",
                "descricao": f"Calor ({temp:.1f} °C)",
                "temperatura": temp,
                "precipitacao": precip,
                "condicao_rag": "dias de calor elevado bebidas frescas fruta churrasco",
                "fator_procura": 1.15,
            }

        return {
            "fonte": "Open-Meteo (Tempo Real)",
            "descricao": f"Tempo ameno/seco ({temp:.1f} °C)",
            "temperatura": temp,
            "precipitacao": precip,
            "condicao_rag": "tempo seco operação normal",
            "fator_procura": 1.0,
        }
    except Exception:
        # 4.º Caso: Fallback determinístico offline caso não exista ligação à rede ou a API falhe
        return {
            "fonte": "Fallback Offline",
            "descricao": "Tempo ameno (16,0 °C — modo offline)",
            "temperatura": 16.0,
            "precipitacao": 0.0,
            "condicao_rag": "operação normal",
            "fator_procura": 1.0,
        }