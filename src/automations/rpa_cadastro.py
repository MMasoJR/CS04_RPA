import csv
import os
from time import sleep
from datetime import datetime
from src.utils.logger import get_logger

logger = get_logger(__name__)

class CadastradorRPA:
    def __init__(self):
        self.pasta_entrada = "data/novos_ativos.csv"
        self.base_oficial = "data/cadastro_ativos.csv"

    def executar_vinculacao(self):
        """Lê os novos ativos e cadastra na base oficial do Digital Twin"""
        logger.info("🤖 [RPA] Iniciando varredura de novos ativos para cadastro...")
        
        if not os.path.exists(self.pasta_entrada):
            logger.warning(f"[RPA] Nenhum arquivo de entrada encontrado em {self.pasta_entrada}.")
            return

        novos_cadastros = []
        
        # Lê a fila de trabalho (ativos recém-chegados)
        with open(self.pasta_entrada, mode='r', encoding='utf-8') as f:
            leitor = csv.DictReader(f)
            for linha in leitor:
                novos_cadastros.append(linha)

        if not novos_cadastros:
            logger.info("[RPA] Fila vazia. Nenhum ativo para processar.")
            return

        # Processa e vincula na base oficial
        logger.info(f"[RPA] Encontrados {len(novos_cadastros)} motores para vincular.")
        
        arquivo_existe = os.path.exists(self.base_oficial)
        
        with open(self.base_oficial, mode='a', newline='', encoding='utf-8') as f:
            # Colunas com nomes exatos para evitar KeyError no Streamlit
            campos = ["TAG", "PLANTA", "AREA", "DATA", "STATUS"]
            escritor = csv.DictWriter(f, fieldnames=campos)
            
            if not arquivo_existe:
                escritor.writeheader()

            for ativo in novos_cadastros:
                # Pega os dados independente se o CSV temporário veio com maiúscula ou minúscula
                tag = ativo.get("TAG", ativo.get("tag", "DESCONHECIDO"))
                planta = ativo.get("Planta", ativo.get("PLANTA", "N/A"))
                area = ativo.get("Area", ativo.get("AREA", "N/A"))
                
                logger.info(f"   [Processando] Vinculando TAG: {tag} à Planta: {planta} | Área: {area}...")
                sleep(1)
                
                # Salvando o vínculo
                escritor.writerow({
                    "TAG": tag,
                    "PLANTA": planta,
                    "AREA": area,
                    "DATA": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
                    "STATUS": "VINCULADO_COM_SUCESSO"
                })
                logger.info(f"   [Sucesso] {tag} registrado na base do Digital Twin!")

        # Limpa a fila de entrada para não duplicar no próximo ciclo
        os.remove(self.pasta_entrada)
        logger.info("🤖 [RPA] Ciclo de cadastro finalizado. Fila de entrada limpa.")

if __name__ == "__main__":
    robo = CadastradorRPA()
    robo.executar_vinculacao()