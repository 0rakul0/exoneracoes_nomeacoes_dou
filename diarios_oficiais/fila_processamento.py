"""Fila SQLite persistente compartilhada entre download e processamento (Windows/CPU)."""
from __future__ import annotations

import sqlite3
from contextlib import closing
from datetime import datetime, timedelta
from pathlib import Path

from diarios_oficiais.config import PROJECT_ROOT

DB_PATH = PROJECT_ROOT / ".cache" / "fila_diarios.sqlite3"


def conectar() -> sqlite3.Connection:
    DB_PATH.parent.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(str(DB_PATH), timeout=60)
    db.row_factory = sqlite3.Row
    db.execute("PRAGMA busy_timeout=60000")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("""
        CREATE TABLE IF NOT EXISTS edicoes (
            arquivo TEXT PRIMARY KEY,
            uf TEXT NOT NULL,
            codigo TEXT NOT NULL,
            data_publicacao TEXT NOT NULL,
            caderno TEXT NOT NULL,
            url TEXT NOT NULL,
            estado TEXT NOT NULL DEFAULT 'pendente',
            tentativas INTEGER NOT NULL DEFAULT 0,
            disponivel_em TEXT NOT NULL DEFAULT '1970-01-01T00:00:00',
            atualizado_em TEXT NOT NULL,
            erro TEXT NOT NULL DEFAULT ''
        )
    """)
    db.execute("""
        CREATE INDEX IF NOT EXISTS ix_fila_edicoes
        ON edicoes (estado, disponivel_em, data_publicacao)
    """)
    db.commit()
    # Migra a fila existente sem apagar tarefas.
    db.execute("BEGIN IMMEDIATE")
    if "assinatura" not in {row["name"] for row in db.execute("PRAGMA table_info(edicoes)")}:
        db.execute("ALTER TABLE edicoes ADD COLUMN assinatura TEXT NOT NULL DEFAULT ''")
    db.execute("""
        CREATE TABLE IF NOT EXISTS datas_coletadas (
            fonte TEXT NOT NULL,
            data_publicacao TEXT NOT NULL,
            revisitar_em TEXT NOT NULL,
            PRIMARY KEY (fonte, data_publicacao)
        )
    """)
    db.commit()
    return db


def assinatura_arquivo(arquivo: Path) -> str:
    stat = arquivo.stat()
    return f"{stat.st_size}:{stat.st_mtime_ns}"


def registrar(uf: str, codigo: str, data: str, caderno: str, url: str,
              arquivo: Path, *, reparar: bool = False) -> None:
    agora = datetime.now().isoformat(timespec="seconds")
    assinatura = assinatura_arquivo(arquivo)
    with closing(conectar()) as db, db:
        db.execute("""
            INSERT INTO edicoes
            (arquivo, uf, codigo, data_publicacao, caderno, url, atualizado_em, assinatura)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(arquivo) DO UPDATE SET
                uf=excluded.uf, codigo=excluded.codigo,
                data_publicacao=excluded.data_publicacao,
                caderno=excluded.caderno, url=excluded.url,
                atualizado_em=CASE WHEN edicoes.estado='processando'
                    THEN edicoes.atualizado_em ELSE excluded.atualizado_em END,
                estado=CASE WHEN
                    (edicoes.assinatura != '' AND edicoes.assinatura != excluded.assinatura)
                    OR (edicoes.estado='concluido' AND ?)
                    THEN 'pendente' ELSE edicoes.estado END,
                tentativas=CASE WHEN
                    (edicoes.assinatura != '' AND edicoes.assinatura != excluded.assinatura)
                    OR (edicoes.estado='concluido' AND ?)
                    THEN 0 ELSE edicoes.tentativas END,
                disponivel_em=CASE WHEN
                    (edicoes.assinatura != '' AND edicoes.assinatura != excluded.assinatura)
                    OR (edicoes.estado='concluido' AND ?)
                    THEN '1970-01-01T00:00:00' ELSE edicoes.disponivel_em END,
                assinatura=excluded.assinatura
        """, (str(arquivo.resolve()), uf, codigo, data, caderno, url, agora,
              assinatura, reparar, reparar, reparar))


def data_em_cache(fonte: str, data: str) -> bool:
    agora = datetime.now().isoformat(timespec="seconds")
    with closing(conectar()) as db:
        return db.execute("""
            SELECT 1 FROM datas_coletadas
            WHERE fonte=? AND data_publicacao=? AND revisitar_em>?
        """, (fonte, data, agora)).fetchone() is not None


def registrar_data(fonte: str, data: str, *, tem_edicoes: bool) -> None:
    # Datas vazias sao reconsultadas mais cedo: portais podem publicar com atraso.
    revisitar = datetime.now() + timedelta(days=7 if tem_edicoes else 1)
    with closing(conectar()) as db, db:
        db.execute("""
            INSERT INTO datas_coletadas VALUES (?, ?, ?)
            ON CONFLICT(fonte, data_publicacao) DO UPDATE SET revisitar_em=excluded.revisitar_em
        """, (fonte, data, revisitar.isoformat(timespec="seconds")))


def proxima() -> dict | None:
    agora = datetime.now().isoformat(timespec="seconds")
    db = conectar()
    try:
        db.execute("BEGIN IMMEDIATE")
        linha = db.execute("""
            SELECT * FROM edicoes
            WHERE estado IN ('pendente', 'erro') AND disponivel_em <= ?
            ORDER BY data_publicacao DESC, tentativas ASC, arquivo
            LIMIT 1
        """, (agora,)).fetchone()
        if linha is None:
            db.commit()
            return None
        db.execute("""
            UPDATE edicoes SET estado='processando', atualizado_em=? WHERE arquivo=?
        """, (agora, linha["arquivo"]))
        db.commit()
        return dict(linha)
    finally:
        db.close()


def finalizar(arquivo: str, assinatura: str | None = None) -> None:
    with closing(conectar()) as db, db:
        db.execute("""
            UPDATE edicoes SET estado='concluido', erro='', atualizado_em=?
            WHERE arquivo=? AND estado='processando' AND (? IS NULL OR assinatura=?)
        """, (datetime.now().isoformat(timespec="seconds"), arquivo, assinatura, assinatura))


def falhar(arquivo: str, erro: Exception, assinatura: str | None = None) -> None:
    with closing(conectar()) as db, db:
        linha = db.execute("SELECT tentativas FROM edicoes WHERE arquivo=?",
                           (arquivo,)).fetchone()
        tentativas = (linha["tentativas"] if linha else 0) + 1
        # Backoff com teto de 6h evita repeticao imediata em portal ou OCR problematico.
        minutos = min(360, 5 * 2 ** min(tentativas - 1, 6))
        agora = datetime.now()
        db.execute("""
            UPDATE edicoes SET estado='erro', tentativas=?,
                disponivel_em=?, atualizado_em=?, erro=?
            WHERE arquivo=? AND estado='processando' AND (? IS NULL OR assinatura=?)
        """, (tentativas, (agora + timedelta(minutes=minutos)).isoformat(timespec="seconds"),
              agora.isoformat(timespec="seconds"), str(erro)[:3000], arquivo, assinatura, assinatura))


def recuperar_interrompidos() -> int:
    with closing(conectar()) as db, db:
        cursor = db.execute("""
            UPDATE edicoes SET estado='pendente', atualizado_em=?
            WHERE estado='processando'
        """, (datetime.now().isoformat(timespec="seconds"),))
        return cursor.rowcount
