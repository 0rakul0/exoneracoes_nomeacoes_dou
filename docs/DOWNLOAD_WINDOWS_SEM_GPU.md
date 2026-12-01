# Download continuo de diarios no Windows sem GPU

Instale somente as dependencias de download no ambiente virtual:
```bat
.venv\Scripts\python.exe -m pip install -r requirements-download.txt
```
Execute `iniciar_download_diarios.bat` ou `python baixar_diarios_windows.py`.
Para converter com Docling, instale tambem `requirements.txt` no ambiente
de processamento. Se desejar a variante CPU do PyTorch, instale-a antes,
com o indice oficial de CPU, em ambiente compativel.

- Hoje, ontem e anteontem sao consultados sempre, em todas as fontes disponiveis.
- Historico em ordem decrescente por data, sem aguardar a proxima edicao de uma fonte que falhou.
- Falhas suspendem apenas a fonte (UF + diario) por 30 minutos; as demais continuam.
- Rodadas historicas limitadas a 60 minutos entre tarefas. Uma requisicao ou edicao longa pode exceder esse limite.
- Datas historicas bem-sucedidas ficam em cache SQLite por sete dias (datas vazias por um dia); datas com falha nao entram no cache.
- A fila existente e migrada automaticamente. Arquivos alterados e concluidos sem Markdown valido ou CSV sao elegiveis a reprocessamento.
- PDFs precisam de cabecalho e marcador EOF; Markdown vazio e ponteiros Git LFS nao sao aceitos. A validacao nao garante integridade estrutural ou qualidade de OCR.
- DOE/BA usa HTML oficial e exige sucesso em todas as materias identificadas antes de marcar a edicao completa. Marcadores antigos nao garantem completude.
- Downloads usam .part e o Markdown e gravado atomicamente.
- O bloqueio de instancia impede dois downloaders ou dois conversores simultaneos no mesmo checkout. Nao execute rotinas legadas que escrevem os mesmos CSVs ao mesmo tempo.
- Logs: `logs/download_diarios.log`, `logs/conversao_diarios.log` e `falhas_coleta.csv`.
- Para interromper, Ctrl+C. Nao apague a fila SQLite durante a execucao.

Portais que exigem login (como o endpoint PDF observado no IOSE/SE)
continuam sendo registrados como falha; nao se contorna autenticacao.
A classificacao "sem edicao informada" indica a resposta do catalogo,
nao uma comprovacao independente de ausencia de publicacao.
