"""Download continuo dos diarios oficiais, sem GPU, Docling, OCR ou argparse.

Execute: python baixar_diarios_windows.py
Edite as constantes abaixo para ajustar o comportamento.
"""
from __future__ import annotations

import heapq
import logging
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

# Evita inicializar validacao spaCy nos coletores somente para download.
from diarios_oficiais.fila_processamento import registrar, data_em_cache, registrar_data
from diarios_oficiais.integridade import pdf_valido, markdown_valido, instancia_unica
from diarios_oficiais.estadual.ba_doe import ALL_SECTIONS_MARKER
from diarios_oficiais.base import BaseGazetteCollector
BaseGazetteCollector.enable_spacy_validation = False

from diarios_oficiais.rodizio_estadual import STATE_SPECS, PendingEdition, _dates_for

INTERVALO_ENTRE_RODADAS_MINUTOS = 60
MAX_DURACAO_RODADA_MINUTOS = 60
INTERVALO_APOS_ERRO_MINUTOS = 15
EXECUTAR_CONTINUAMENTE = True
PULAR_ANOS_COMPLETOS = False  # PDF pode faltar mesmo quando o Markdown do ano ja esta completo.
BAIXAR_HTML_BA = True         # DOE/BA publico oferece HTML, nao PDF sem autenticacao.
VALIDAR_PDF_EXISTENTE = True
INTERVALO_ATUALIZACAO_RECENTES_MINUTOS = 60
QUANTIDADE_DIAS_RECENTES = 3
TENTATIVAS_POR_DOWNLOAD = 1
TIMEOUT_REQUISICAO_SEGUNDOS = 15
PAUSA_UF_COM_ERRO_MINUTOS = 30

# Evita insistir no mesmo estado quando a fonte esta indisponivel.
UF_EM_PAUSA: dict[tuple[str, str], float] = {}

RAIZ = Path(__file__).resolve().parent
LOG_DIR = RAIZ / "logs"
LOG_DIR.mkdir(parents=True, exist_ok=True)
ARQUIVO_LOG = LOG_DIR / "download_diarios.log"


def logger_configurado() -> logging.Logger:
    logger = logging.getLogger("download_diarios")
    logger.setLevel(logging.INFO)
    if not logger.handlers:
        fmt = logging.Formatter("%(asctime)s | %(levelname)s | %(message)s")
        for handler in (
            logging.FileHandler(ARQUIVO_LOG, encoding="utf-8"),
            logging.StreamHandler(sys.stdout),
        ):
            handler.setFormatter(fmt)
            logger.addHandler(handler)
        logger.propagate = False
    return logger


def configurar_coletor(coletor):
    """Configura uma unica tentativa por arquivo e timeout curto."""
    coletor.max_attempts = TENTATIVAS_POR_DOWNLOAD
    coletor.http_timeout_seconds = TIMEOUT_REQUISICAO_SEGUNDOS
    return coletor


def fonte_disponivel(uf: str, codigo: str) -> bool:
    return time.monotonic() >= UF_EM_PAUSA.get((uf, codigo), 0)


def pausar_fonte(uf: str, codigo: str, logger: logging.Logger) -> None:
    limite = time.monotonic() + PAUSA_UF_COM_ERRO_MINUTOS * 60
    if fonte_disponivel(uf, codigo):
        logger.warning(
            "PULANDO FONTE %s/%s por %s minutos apos falha; seguindo para outras fontes.",
            uf, codigo, PAUSA_UF_COM_ERRO_MINUTOS,
        )
    UF_EM_PAUSA[(uf, codigo)] = limite


def processar_edicao(item, logger: logging.Logger) -> tuple[int, int, int]:
    """Processa uma edicao; retorna (baixados, existentes, falhas)."""
    uf, coletor, edicao = item.state, item.collector, item.edition
    try:
        markdown = coletor.markdown_path_for(edicao)
        destino = markdown.with_suffix(".pdf")
        csv_path = coletor.yearly_csv_path_for(edicao.publication_date)
        if uf == "BA" and coletor.gazette_code == "DOBA":
            if not BAIXAR_HTML_BA:
                return 0, 0, 0
            existente = markdown_valido(markdown, ALL_SECTIONS_MARKER)
            if not existente:
                coletor.load_or_create_markdown(edicao, markdown)
            if not markdown_valido(markdown, ALL_SECTIONS_MARKER):
                raise RuntimeError("Markdown BA incompleto ou invalido")
            registrar(uf, coletor.gazette_code, edicao.publication_date.isoformat(),
                      edicao.section, edicao.url, markdown, reparar=not csv_path.is_file())
            logger.info("HTML | BA | %s | %s", edicao.publication_date, markdown)
            return (0, 1, 0) if existente else (1, 0, 0)

        if destino.exists() and (not VALIDAR_PDF_EXISTENTE or pdf_valido(destino)):
            registrar(uf, coletor.gazette_code, edicao.publication_date.isoformat(),
                      edicao.section, edicao.url, destino,
                       reparar=not markdown_valido(markdown) or not csv_path.is_file())
            return 0, 1, 0

        destino.parent.mkdir(parents=True, exist_ok=True)
        temporario = destino.with_name(destino.name + ".part")
        try:
            temporario.unlink(missing_ok=True)
            resultado = coletor.download_edition_pdf(edicao, temporario)
            if resultado is not None and Path(resultado) != temporario:
                raise RuntimeError("Coletor retornou arquivo diferente do destino temporario")
            if not pdf_valido(temporario):
                raise RuntimeError("Arquivo recebido nao possui cabecalho PDF valido")
            os.replace(temporario, destino)
            registrar(uf, coletor.gazette_code, edicao.publication_date.isoformat(),
                      edicao.section, edicao.url, destino, reparar=True)
            logger.info("BAIXADO | %s | %s | %s", uf, edicao.publication_date, destino)
            return 1, 0, 0
        finally:
            temporario.unlink(missing_ok=True)
    except Exception as exc:
        logger.exception("FALHA | %s | %s | %s", uf, edicao.publication_date, edicao.section)
        try:
            coletor.record_collection_failure(edicao, "download_pdf", exc)
        except Exception:
            logger.exception("Falha ao registrar erro de %s", uf)
        pausar_fonte(uf, coletor.gazette_code, logger)
        return 0, 0, 1


def inicializar_fontes(logger):
    fontes = []
    falhas = 0
    for uf, specs in STATE_SPECS:
        for spec in specs:
            try:
                fontes.append((uf, spec, configurar_coletor(spec.collector_factory())))
            except Exception:
                logger.exception("Falha ao inicializar fonte %s; seguindo", uf)
                falhas += 1
    return fontes, falhas


def coletar_data(uf, spec, coletor, dia, logger):
    """Uma consulta por vez; uma falha nunca avanca o cache dessa data."""
    codigo = coletor.gazette_code
    chave = f"{uf}/{codigo}"
    contagem = [0, 0, 0]
    try:
        edicoes = coletor.list_editions(dia)
        destinos = {}
        for edicao in edicoes:
            caminho = coletor.markdown_path_for(edicao)
            if caminho in destinos and destinos[caminho] != edicao.url:
                raise RuntimeError(f"Edicoes diferentes com mesmo destino: {caminho}")
            destinos[caminho] = edicao.url
    except Exception:
        logger.exception("Falha ao listar %s %s", chave, dia)
        pausar_fonte(uf, codigo, logger)
        return (0, 0, 1)
    for edicao in edicoes:
        resultado = processar_edicao(PendingEdition(uf, coletor, edicao, spec.parser), logger)
        for i in range(3):
            contagem[i] += resultado[i]
        if resultado[2]:
            break
    if not contagem[2]:
        if not (codigo == "DOBA" and not BAIXAR_HTML_BA):
            registrar_data(chave, dia.isoformat(), tem_edicoes=bool(edicoes))
        if not edicoes:
            logger.info("SEM EDICAO INFORMADA | %s | %s", chave, dia)
    return tuple(contagem)


def coletar_recentes(logger, fontes=None):
    contagem = [0, 0, 0]
    if fontes is None:
        fontes, contagem[2] = inicializar_fontes(logger)
    hoje = datetime.now().date()
    for atraso in range(QUANTIDADE_DIAS_RECENTES):
        dia = hoje - timedelta(days=atraso)
        for uf, spec, coletor in fontes:
            if fonte_disponivel(uf, coletor.gazette_code):
                resultado = coletar_data(uf, spec, coletor, dia, logger)
                for i in range(3):
                    contagem[i] += resultado[i]
    logger.info("Recentes verificados | novos=%s existentes=%s falhas=%s", *contagem)
    return tuple(contagem)


def coletar_rodada(logger: logging.Logger) -> tuple[int, int, int]:
    fontes, falhas = inicializar_fontes(logger)
    totais = [0, 0, falhas]

    def acumular(resultado):
        for i in range(3):
            totais[i] += resultado[i]

    acumular(coletar_recentes(logger, fontes))
    hoje = datetime.now().date()
    limite = time.monotonic() + MAX_DURACAO_RODADA_MINUTOS * 60
    proxima_verificacao = time.monotonic() + INTERVALO_ATUALIZACAO_RECENTES_MINUTOS * 60
    filas = []
    contador = 0

    def avancar(uf, spec, coletor, iterator):
        nonlocal contador
        if not fonte_disponivel(uf, coletor.gazette_code):
            return
        for dia in iterator:
            if dia > hoje - timedelta(days=QUANTIDADE_DIAS_RECENTES):
                continue
            if PULAR_ANOS_COMPLETOS and coletor.is_year_complete(dia.year):
                continue
            if data_em_cache(f"{uf}/{coletor.gazette_code}", dia.isoformat()):
                continue
            contador += 1
            heapq.heappush(filas, (-dia.toordinal(), contador, dia, uf, spec, coletor, iterator))
            return

    for uf, spec, coletor in fontes:
        codigo = coletor.gazette_code
        if not fonte_disponivel(uf, codigo):
            continue
        try:
            avancar(uf, spec, coletor, iter(_dates_for(coletor, hoje)))
        except Exception:
            logger.exception("Falha ao inicializar historico %s/%s", uf, codigo)
            totais[2] += 1
            pausar_fonte(uf, codigo, logger)

    while filas and time.monotonic() < limite:
        if time.monotonic() >= proxima_verificacao:
            acumular(coletar_recentes(logger, fontes))
            proxima_verificacao = time.monotonic() + INTERVALO_ATUALIZACAO_RECENTES_MINUTOS * 60
        _, _, dia, uf, spec, coletor, iterator = heapq.heappop(filas)
        if not fonte_disponivel(uf, coletor.gazette_code):
            continue
        resultado = coletar_data(uf, spec, coletor, dia, logger)
        acumular(resultado)
        if not resultado[2]:
            avancar(uf, spec, coletor, iterator)
        # Datas com erro nao entram no cache; sera possivel tentar novamente.
    if filas:
        logger.info("Limite da rodada historica atingido; progresso preservado na fila SQLite.")
    for _, _, coletor in fontes:
        coletor.session.close()
    return tuple(totais)


def executar() -> int:
    logger = logger_configurado()
    logger.info("Download sem processamento iniciado. Para encerrar use Ctrl+C.")
    while True:
        erro_geral = False
        inicio = time.monotonic()
        try:
            novos, existentes, falhas = coletar_rodada(logger)
            logger.info("Rodada concluida: novos=%s existentes=%s falhas=%s",
                        novos, existentes, falhas)
        except KeyboardInterrupt:
            logger.info("Interrompido pelo usuario")
            return 0
        except Exception:
            erro_geral = True
            logger.exception("Falha geral na rodada")
        if not EXECUTAR_CONTINUAMENTE:
            return 1 if erro_geral else 0
        espera = (INTERVALO_APOS_ERRO_MINUTOS * 60 if erro_geral
                  else (PAUSA_UF_COM_ERRO_MINUTOS if falhas else INTERVALO_ENTRE_RODADAS_MINUTOS) * 60)
        if not erro_geral:
            espera = max(30, espera - (time.monotonic() - inicio))
        logger.info("Proxima rodada apos %.1f minutos", espera / 60)
        try:
            time.sleep(espera)
        except KeyboardInterrupt:
            logger.info("Interrompido pelo usuario")
            return 0


if __name__ == "__main__":
    with instancia_unica("download_diarios"):
        raise SystemExit(executar())
