"""
scripts/retrain_anomaly_model.py

Retreina o Isolation Forest com o historico atual de leituras processadas,
lido da tabela processed_readings do banco (CS04). O pipeline ja retreina
sozinho a cada RETRAIN_EVERY_CYCLES ciclos; este script serve para forcar
um retreino manual.

Uso:
    python -m scripts.retrain_anomaly_model
"""
from src.intelligence.anomaly_model import AnomalyDetector
from src.loader.db_loader import DataLoader
from src.utils.logger import get_logger

logger = get_logger("retrain_anomaly_model")


def main():
    loader = DataLoader()
    try:
        retrained = AnomalyDetector().retrain(loader.session)
    finally:
        loader.close()

    if retrained:
        logger.info("[Retrain] Modelo de anomalias atualizado com sucesso (treinado com dados do banco).")
    else:
        logger.info("[Retrain] Historico ainda insuficiente — continuando com fallback baseado em regra.")


if __name__ == "__main__":
    main()
