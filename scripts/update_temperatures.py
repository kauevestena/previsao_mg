#!/usr/bin/env python3
"""
Script para baixar a malha municipal de Minas Gerais (UF 31 - 853 municípios) na API do IBGE
com generalização cartográfica compatível com escala estadual (`qualidade=minima` + quantização
de precisão de coordenadas para 4 casas decimais) e coletar as temperaturas reais em tempo real
(atual, mínima e máxima diária) via API pública Open-Meteo, armazenando tudo no mesmo arquivo
GeoJSON (`data/minas_gerais_municipios.geojson`).
"""

import datetime
import json
import logging
import math
import os
import random
import tempfile
import time
from email.utils import parsedate_to_datetime
from typing import Dict, List, Optional, Tuple

import requests

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
)

# Minas Gerais = UF 31 (853 municípios)
IBGE_MUNICIPIOS_URL = "https://servicodados.ibge.gov.br/api/v1/localidades/estados/31/municipios"
# Generalização cartográfica do IBGE compatível com visualização em escala estadual (qualidade=minima)
IBGE_MALHA_URL = (
    "https://servicodados.ibge.gov.br/api/v3/malhas/estados/31"
    "?formato=application/vnd.geo+json&qualidade=minima&intrarregiao=municipio"
)
OPEN_METEO_URL = "https://api.open-meteo.com/v1/forecast"
# Orçamento conservador: até 60 localidades a cada 7 s, abaixo de 600/minuto.
MAX_BATCH_SIZE = 60
REQUEST_INTERVAL_SECONDS = 7
MAX_ATTEMPTS = 3
MAX_RETRY_DELAY_SECONDS = 120
RETRYABLE_STATUS_CODES = {429, 500, 502, 503, 504}
TEMPERATURE_FIELDS = ("temp_atual", "temp_min", "temp_max")

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GEOJSON_PATH = os.path.join(BASE_DIR, "data", "minas_gerais_municipios.geojson")
OLD_PR_GEOJSON_PATH = os.path.join(BASE_DIR, "data", "parana_municipios.geojson")


def generalize_ring(ring: List[List[float]], precision: int = 4) -> List[List[float]]:
    """
    Aplica truncamento de precisão de coordenadas (4 casas decimais ~ 11m, ideal para escala estadual)
    e remove vértices consecutivos colineares/duplicados gerados pelo arredondamento, preservando
    o fechamento topológico de anéis válidos (>= 4 pontos).
    """
    if not ring:
        return ring
    dedup: List[List[float]] = []
    for pt in ring:
        rounded = [round(float(pt[0]), precision), round(float(pt[1]), precision)]
        if not dedup or dedup[-1] != rounded:
            dedup.append(rounded)
    if dedup and dedup[0] != dedup[-1]:
        dedup.append(list(dedup[0]))
    if len(dedup) < 4:
        return [[round(float(p[0]), precision), round(float(p[1]), precision)] for p in ring]
    return dedup


def generalize_geometry(geometry: dict, precision: int = 4) -> dict:
    """Generaliza as coordenadas de um Polygon ou MultiPolygon para visualização em escala estadual."""
    gtype = geometry.get("type", "")
    coords = geometry.get("coordinates", [])
    if gtype == "Polygon":
        geometry["coordinates"] = [generalize_ring(ring, precision) for ring in coords]
    elif gtype == "MultiPolygon":
        geometry["coordinates"] = [
            [generalize_ring(ring, precision) for ring in poly] for poly in coords
        ]
    return geometry


def polygon_centroid(geometry: dict) -> Tuple[float, float]:
    """Calcula o centroide aproximado (lon, lat) de um Polygon ou MultiPolygon."""
    coords = geometry.get("coordinates", [])
    gtype = geometry.get("type", "")
    ring = []
    if gtype == "Polygon" and coords:
        ring = coords[0]
    elif gtype == "MultiPolygon" and coords and coords[0]:
        ring = max(coords, key=lambda poly: len(poly[0]) if poly else 0)[0]
    if not ring:
        return (-44.38, -18.51)
    lons = [p[0] for p in ring]
    lats = [p[1] for p in ring]
    return (round(sum(lons) / len(lons), 4), round(sum(lats) / len(lats), 4))


def ensure_base_geojson() -> dict:
    """
    Garante que o arquivo GeoJSON dos 853 municípios de Minas Gerais exista e esteja
    com generalização cartográfica adequada à escala estadual.
    """
    os.makedirs(os.path.dirname(GEOJSON_PATH), exist_ok=True)

    # Remove o GeoJSON antigo do Paraná se ainda existir
    if os.path.exists(OLD_PR_GEOJSON_PATH):
        try:
            os.remove(OLD_PR_GEOJSON_PATH)
            logging.info("Arquivo antigo %s removido.", OLD_PR_GEOJSON_PATH)
        except OSError:
            pass

    if os.path.exists(GEOJSON_PATH):
        try:
            with open(GEOJSON_PATH, "r", encoding="utf-8") as f:
                data = json.load(f)
            if data.get("type") == "FeatureCollection" and len(data.get("features", [])) == 853:
                logging.info("GeoJSON base de Minas Gerais encontrado em %s (853 municípios).", GEOJSON_PATH)
                for feat in data["features"]:
                    props = feat.setdefault("properties", {})
                    if "lat" not in props or "lon" not in props:
                        lon, lat = polygon_centroid(feat.get("geometry", {}))
                        props["lat"] = lat
                        props["lon"] = lon
                return data
        except Exception as exc:
            logging.warning("Falha ao ler GeoJSON existente (%s). Baixando novamente...", exc)

    logging.info("Baixando lista de 853 municípios de Minas Gerais na API do IBGE...")
    resp_mun = requests.get(IBGE_MUNICIPIOS_URL, timeout=30)
    resp_mun.raise_for_status()
    municipios_raw = resp_mun.json()
    nomes_por_codigo = {str(m["id"]): m["nome"] for m in municipios_raw}

    logging.info(
        "Baixando malha municipal de Minas Gerais com generalização estadual (qualidade=minima) na API do IBGE..."
    )
    resp_malha = requests.get(IBGE_MALHA_URL, timeout=60)
    resp_malha.raise_for_status()
    geojson = resp_malha.json()

    for feature in geojson.get("features", []):
        feature["geometry"] = generalize_geometry(feature.get("geometry", {}), precision=4)
        props = feature.setdefault("properties", {})
        cod = str(props.get("codarea", ""))
        lon, lat = polygon_centroid(feature.get("geometry", {}))
        props["cod_ibge"] = cod
        props["nome"] = nomes_por_codigo.get(cod, f"Município {cod}")
        props["lat"] = lat
        props["lon"] = lon
        props.setdefault("temp_atual", None)
        props.setdefault("temp_min", None)
        props.setdefault("temp_max", None)
    return geojson


def retry_after_seconds(value: Optional[str]) -> float:
    if not value:
        return 0
    try:
        return max(0, int(value))
    except ValueError:
        try:
            retry_at = parsedate_to_datetime(value)
            if retry_at.tzinfo is None:
                retry_at = retry_at.replace(tzinfo=datetime.timezone.utc)
            return max(0, (retry_at - datetime.datetime.now(datetime.timezone.utc)).total_seconds())
        except (ValueError, TypeError, OverflowError):
            return 0


def parse_temperature(value) -> Optional[float]:
    if isinstance(value, (float, int)) and not isinstance(value, bool) and math.isfinite(value):
        return round(value, 1)
    return None


def first_daily_value(daily: dict, field: str) -> Optional[float]:
    values = daily.get(field)
    return parse_temperature(values[0]) if isinstance(values, list) and values else None


def fetch_open_meteo_batch(
    session: requests.Session, batch_idx: int, features_batch: List[dict]
) -> Tuple[int, Dict[str, Dict[str, Optional[float]]]]:
    """
    Consulta a API pública Open-Meteo para um lote de municípios usando suas coordenadas (lat, lon).
    Retorna (batch_idx, {cod_ibge: {"temp_atual": ..., "temp_min": ..., "temp_max": ...}}).
    """
    lats = ",".join(str(f["properties"]["lat"]) for f in features_batch)
    lons = ",".join(str(f["properties"]["lon"]) for f in features_batch)

    params = {
        "latitude": lats,
        "longitude": lons,
        "current": "temperature_2m",
        "daily": "temperature_2m_max,temperature_2m_min",
        "timezone": "America/Sao_Paulo",
        "forecast_days": 1,
    }

    for attempt in range(MAX_ATTEMPTS):
        status = None
        retry_after = 0
        try:
            resp = session.get(OPEN_METEO_URL, params=params, timeout=(10, 30))
            resp.raise_for_status()
        except requests.HTTPError as exc:
            status = exc.response.status_code if exc.response is not None else None
            if status not in RETRYABLE_STATUS_CODES or attempt + 1 == MAX_ATTEMPTS:
                raise
            retry_after = retry_after_seconds(exc.response.headers.get("Retry-After"))
            if retry_after > MAX_RETRY_DELAY_SECONDS:
                logging.warning("Open-Meteo pediu %.0f s de espera; lote %d interrompido.", retry_after, batch_idx)
                raise
        except (requests.ConnectionError, requests.Timeout):
            if attempt + 1 == MAX_ATTEMPTS:
                raise
        else:
            payload = resp.json()
            break

        delay = max(retry_after, (30 if status == 429 else REQUEST_INTERVAL_SECONDS) * 2**attempt)
        delay = min(MAX_RETRY_DELAY_SECONDS, delay + random.uniform(0, 2))
        logging.warning("Lote %d: %s; nova tentativa em %.0f s.", batch_idx, status or "falha de rede", delay)
        time.sleep(delay)

    if isinstance(payload, dict):
        payload = [payload]
    if not isinstance(payload, list) or len(payload) != len(features_batch):
        raise ValueError(f"Lote {batch_idx}: Open-Meteo não devolveu um resultado por município.")

    results: Dict[str, Dict[str, Optional[float]]] = {}
    for feat, item in zip(features_batch, payload, strict=True):
        if not isinstance(item, dict) or item.get("error"):
            raise ValueError(f"Lote {batch_idx}: resultado inválido de Open-Meteo.")
        cod = str(feat["properties"]["cod_ibge"])
        current = item.get("current") or {}
        daily = item.get("daily") or {}
        if not isinstance(current, dict) or not isinstance(daily, dict):
            raise ValueError(f"Lote {batch_idx}: blocos de temperatura inválidos para município {cod}.")
        results[cod] = {
            "temp_atual": parse_temperature(current.get("temperature_2m")),
            "temp_min": first_daily_value(daily, "temperature_2m_min"),
            "temp_max": first_daily_value(daily, "temperature_2m_max"),
        }

    return batch_idx, results


def save_geojson(geojson: dict) -> None:
    """Substitui o último snapshot só depois de gravar todo o novo arquivo."""
    temporary_file = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="utf-8", dir=os.path.dirname(GEOJSON_PATH), delete=False
        ) as f:
            temporary_file = f.name
            json.dump(geojson, f, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
        os.replace(temporary_file, GEOJSON_PATH)
    finally:
        if temporary_file is not None and os.path.exists(temporary_file):
            os.unlink(temporary_file)


def update_all_counties(batch_size: int = MAX_BATCH_SIZE) -> None:
    """
    Atualiza as temperaturas (atual, mínima e máxima) de todos os 853 municípios de Minas Gerais
    e salva no mesmo arquivo GeoJSON (`data/minas_gerais_municipios.geojson`).
    """
    if not 1 <= batch_size <= MAX_BATCH_SIZE:
        raise ValueError(f"O lote deve ter entre 1 e {MAX_BATCH_SIZE} municípios.")
    geojson = ensure_base_geojson()
    features = geojson.get("features", [])
    if not features:
        raise ValueError("Nenhuma feature encontrada no GeoJSON.")

    logging.info(
        "Coletando temperaturas reais (atual, mínima e máxima) via API pública Open-Meteo para %d municípios de MG...",
        len(features),
    )

    batches = [features[i : i + batch_size] for i in range(0, len(features), batch_size)]
    all_results: Dict[str, Dict[str, Optional[float]]] = {}

    with requests.Session() as session:
        for idx, batch in enumerate(batches, start=1):
            if idx > 1:
                time.sleep(REQUEST_INTERVAL_SECONDS)
            b_idx, b_res = fetch_open_meteo_batch(session, idx, batch)
            all_results.update(b_res)
            logging.info("Lote %d/%d concluído (%d/%d municípios).", b_idx, len(batches),
                         len(all_results), len(features))

    now_iso = datetime.datetime.now(datetime.timezone.utc).isoformat()
    ok_count = 0
    complete_count = 0
    for feat in features:
        props = feat["properties"]
        data = all_results[str(props["cod_ibge"])]
        # Nunca carregar valores antigos para o snapshot novo. A ausência de uma
        # métrica diária também não autoriza substituí-la pela temperatura atual.
        props.update(data)
        has_data = any(value is not None for value in data.values())
        complete = all(value is not None for value in data.values())
        props["atualizado_em"] = now_iso if has_data else None
        props["fonte_dados"] = "Open-Meteo API"
        props["status_coleta"] = "ok" if complete else "parcial" if has_data else "sem_dados"
        ok_count += has_data
        complete_count += complete

    if not ok_count:
        raise ValueError("Open-Meteo não devolveu temperaturas utilizáveis; snapshot anterior preservado.")

    atuais, mins, maxs = (
        [f["properties"][field] for f in features if f["properties"][field] is not None]
        for field in TEMPERATURE_FIELDS
    )

    geojson["metadata"] = {
        "estado": "Minas Gerais (MG)",
        "codigo_uf": 31,
        "fonte_geometria": "IBGE - Malha Municipal de Minas Gerais (UF 31) com Generalização Cartográfica Estadual (qualidade=minima, precisão 4 casas decimais)",
        "fonte_meteorologia": "Open-Meteo Weather Forecast API",
        "atualizado_em": now_iso,
        "total_municipios": len(features),
        "municipios_atualizados_com_sucesso": ok_count,
        "status_ultima_coleta": "ok" if complete_count == len(features) else "parcial",
        "resumo_estadual": {
            "temp_atual_min": min(atuais) if atuais else None,
            "temp_atual_max": max(atuais) if atuais else None,
            "temp_min_absoluta": min(mins) if mins else None,
            "temp_max_absoluta": max(maxs) if maxs else None,
        },
    }

    save_geojson(geojson)

    logging.info(
        "Sucesso! %d/%d municípios de Minas Gerais atualizados no arquivo %s.",
        ok_count,
        len(features),
        GEOJSON_PATH,
    )


if __name__ == "__main__":
    update_all_counties()
