import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest.mock import patch

from diarios_oficiais import fila_processamento as fila
from diarios_oficiais.integridade import pdf_valido, markdown_valido, gravar_markdown_atomico
from diarios_oficiais.estadual.ba_doe import BaDoeCollector, ALL_SECTIONS_MARKER
from diarios_oficiais.base import Edition
import baixar_diarios_windows as download


class TestIntegridade(unittest.TestCase):
    def test_pdf_e_markdown(self):
        with tempfile.TemporaryDirectory() as tmp:
            pdf = Path(tmp) / "a.pdf"
            pdf.write_bytes(b"%PDF-1.7\nincompleto")
            self.assertFalse(pdf_valido(pdf))
            pdf.write_bytes(b"%PDF-1.7\n%%EOF\n")
            self.assertTrue(pdf_valido(pdf))
            md = Path(tmp) / "a.md"
            md.write_text("version https://git-lfs.github.com/spec/v1\nsize 123", encoding="utf-8")
            self.assertFalse(markdown_valido(md))
            md.write_text("## Pagina 1\n\n<!-- paginas 1-1 -->", encoding="utf-8")
            self.assertFalse(markdown_valido(md))
            gravar_markdown_atomico(md, "## Nomeacao\nAto administrativo")
            self.assertTrue(markdown_valido(md))
            with self.assertRaises(RuntimeError):
                gravar_markdown_atomico(md, "")
            self.assertTrue(markdown_valido(md))

    def test_ba_nao_salva_materias_parciais(self):
        with tempfile.TemporaryDirectory() as tmp:
            coletor = BaDoeCollector()
            md = Path(tmp) / "ba.md"
            edicao = Edition(date(2026, 1, 2), "DOE BA", "https://doe.ba.gov.br/portal/visualizacoes/html/1")
            summary = '<li><a class="linkMateria" identificador="1">A</a></li><li><a class="linkMateria" identificador="2">B</a></li>'
            with patch.object(coletor, "fetch_text", side_effect=[summary, "<p>Texto valido</p>", RuntimeError("timeout")]):
                with self.assertRaisesRegex(RuntimeError, "incompleta"):
                    coletor.load_or_create_markdown(edicao, md)
            self.assertFalse(md.exists())
            with patch.object(coletor, "fetch_text", side_effect=[summary, "<p>Texto valido</p>", "<p>Outro ato</p>"]):
                coletor.load_or_create_markdown(edicao, md)
            self.assertTrue(markdown_valido(md, ALL_SECTIONS_MARKER))


class TestFila(unittest.TestCase):
    def test_reprocessamento_e_cache(self):
        with tempfile.TemporaryDirectory() as tmp:
            with patch.object(fila, "DB_PATH", Path(tmp) / "fila.sqlite3"):
                arq = Path(tmp) / "edicao.pdf"
                arq.write_bytes(b"pdf original")
                args = ("BA", "DOBA", "2026-01-02", "DOE", "https://example.org", arq)
                fila.registrar(*args)
                item = fila.proxima()
                self.assertIsNotNone(item)
                fila.finalizar(item["arquivo"], item["assinatura"])
                self.assertIsNone(fila.proxima())
                fila.registrar(*args, reparar=True)
                item = fila.proxima()
                self.assertIsNotNone(item)
                arq.write_bytes(b"pdf alterado e maior")
                fila.registrar(*args)
                fila.finalizar(item["arquivo"], item["assinatura"])
                novo = fila.proxima()
                self.assertNotEqual(novo["assinatura"], item["assinatura"])
                self.assertEqual(fila.recuperar_interrompidos(), 1)
                self.assertIsNotNone(fila.proxima())
                self.assertFalse(fila.data_em_cache("BA/DOBA", "2026-01-02"))
                fila.registrar_data("BA/DOBA", "2026-01-02", tem_edicoes=False)
                self.assertTrue(fila.data_em_cache("BA/DOBA", "2026-01-02"))

    def test_isolamento_por_fonte(self):
        with patch.dict(download.UF_EM_PAUSA, {}, clear=True):
            download.pausar_fonte("BA", "DOELBA", download.logging.getLogger("test"))
            self.assertFalse(download.fonte_disponivel("BA", "DOELBA"))
            self.assertTrue(download.fonte_disponivel("BA", "DOBA"))
            self.assertTrue(download.fonte_disponivel("RJ", "DOERJ"))


if __name__ == "__main__":
    unittest.main()
