"""
src/collector/sensor_simulator.py
Coleta de dados dos motores (RECONSTRUÍDO — o arquivo original se perdeu).

Reconstruído a partir dos CSVs reais do pipeline (raw_readings.csv):
  - catálogo dos 15 motores (corrente/RPM/tensão nominais recuperados dos dados);
  - duas fontes: "iot_simulator" (sensores simulados) e "csv_legacy"
    (exportação do sistema legado em data/legacy_export.csv, com alarmes);
  - dados "sujos" como no original: ~4% das temperaturas em °F e ~3% das
    vibrações em in/s, para o transformer converter.
O formato do RawSensorPayload é idêntico ao dos registros antigos.
"""
import csv
import os
import random
from dataclasses import dataclass
from datetime import datetime
from typing import List

from config.settings import settings
from src.utils.logger import get_logger

logger = get_logger("collector")

# (tag, kW, V, A, RPM) — corrente, RPM e tensão recuperados dos dados reais;
# a potência (kW) é a classe comercial mais próxima.
_SPECS = [
    ("MTR-001", 75.0, 380.0, 145.0, 1760),
    ("MTR-002", 110.0, 380.0, 210.0, 1480),
    ("MTR-003", 45.0, 380.0, 87.0, 1750),
    ("MTR-004", 30.0, 380.0, 58.0, 900),
    ("MTR-005", 22.0, 380.0, 43.0, 1460),
    ("MTR-006", 150.0, 440.0, 240.0, 1480),
    ("MTR-007", 11.0, 220.0, 38.0, 6000),
    ("MTR-008", 15.0, 220.0, 52.0, 8000),
    ("MTR-009", 45.0, 380.0, 87.0, 1750),
    ("MTR-010", 15.0, 380.0, 30.0, 3500),
    ("MTR-011", 55.0, 380.0, 105.0, 1750),
    ("MTR-012", 55.0, 380.0, 105.0, 1750),
    ("MTR-013", 110.0, 440.0, 160.0, 1750),
    ("MTR-014", 75.0, 380.0, 140.0, 3000),
    ("MTR-015", 75.0, 380.0, 140.0, 3000),
]

MOTOR_CATALOG = [
    {
        "asset_tag": tag, "name": f"Motor {tag}", "location": "Planta SP",
        "manufacturer": "WEG", "model": "W22",
        "rated_power_kw": kw, "rated_voltage_v": volts, "rated_current_a": amps, "rated_rpm": rpm,
    }
    for tag, kw, volts, amps, rpm in _SPECS
]


@dataclass
class RawSensorPayload:
    asset_tag: str
    source: str
    collected_at: str
    raw_temperature: float
    raw_vibration: float
    raw_current: float
    raw_voltage: float
    raw_rpm: float
    raw_power_factor: float
    raw_operating_hours: float
    raw_unit_temperature: str = "C"
    raw_unit_vibration: str = "mm/s"
    has_anomaly: bool = False
    notes: str = ""


class IoTSimulator:
    """Sensores simulados: uma leitura por motor a cada coleta."""

    def __init__(self, num_motors: int = None):
        n = num_motors or settings.num_motors
        self.catalog = MOTOR_CATALOG[: max(1, min(n, len(MOTOR_CATALOG)))]
        self._hours = {m["asset_tag"]: random.uniform(500, 9000) for m in self.catalog}

    def collect(self) -> List[RawSensorPayload]:
        agora = datetime.utcnow().isoformat()
        leituras = []
        for m in self.catalog:
            tag = m["asset_tag"]
            temp = random.gauss(45.0, 1.5)
            vib = max(0.1, random.gauss(2.4, 0.3))
            unit_t, unit_v = "C", "mm/s"
            if random.random() < 0.04:                 # dado sujo: °F
                temp, unit_t = temp * 9 / 5 + 32, "F"
            if random.random() < 0.03:                 # dado sujo: in/s
                vib, unit_v = vib / 25.4, "in/s"
            self._hours[tag] += 0.01
            leituras.append(RawSensorPayload(
                asset_tag=tag, source="iot_simulator", collected_at=agora,
                raw_temperature=round(temp, 2), raw_vibration=round(vib, 3),
                raw_current=round(m["rated_current_a"] * random.uniform(0.65, 0.95), 2),
                raw_voltage=round(m["rated_voltage_v"] * random.gauss(1.0, 0.01), 1),
                raw_rpm=round(m["rated_rpm"] * (1 - random.uniform(0.0, 0.05)), 1),
                raw_power_factor=round(random.uniform(0.80, 0.94), 3),
                raw_operating_hours=round(self._hours[tag], 2),
                raw_unit_temperature=unit_t, raw_unit_vibration=unit_v,
            ))
        return leituras


class LegacyCsvCollector:
    """Exportação do sistema legado (data/legacy_export.csv). Cada coleta traz
    só as linhas novas desde a última leitura (a primeira coleta importa tudo)."""

    COLUMNS = ["timestamp", "asset_tag", "temperature", "vibration", "current",
               "voltage", "rpm", "power_factor", "operating_hours", "alarm"]

    def __init__(self, path: str = os.path.join("data", "legacy_export.csv")):
        self.path = path
        self._cursor = 0

    def collect(self) -> List[RawSensorPayload]:
        if not os.path.exists(self.path):
            return []
        leituras = []
        try:
            with open(self.path, encoding="utf-8", newline="") as fh:
                linhas = list(csv.DictReader(fh))
            for linha in linhas[self._cursor:]:
                alarme = (linha.get("alarm") or "").strip()
                leituras.append(RawSensorPayload(
                    asset_tag=linha["asset_tag"], source="csv_legacy", collected_at=linha["timestamp"],
                    raw_temperature=float(linha["temperature"]), raw_vibration=float(linha["vibration"]),
                    raw_current=float(linha["current"]), raw_voltage=float(linha["voltage"]),
                    raw_rpm=float(linha["rpm"]), raw_power_factor=float(linha["power_factor"]),
                    raw_operating_hours=float(linha["operating_hours"]),
                    has_anomaly=bool(alarme), notes=f"legacy_alarm={alarme}" if alarme else "",
                ))
            self._cursor = len(linhas)
        except (OSError, KeyError, ValueError) as exc:
            logger.error(f"[Collector] Falha ao ler {self.path}: {exc}")
        return leituras


class DataCollector:
    def __init__(self):
        self.iot = IoTSimulator()
        self.csv = LegacyCsvCollector()

    def collect_all(self) -> List[RawSensorPayload]:
        leituras = self.iot.collect() + self.csv.collect()
        logger.info(f"[Collector] {len(leituras)} leitura(s) coletada(s)")
        return leituras
