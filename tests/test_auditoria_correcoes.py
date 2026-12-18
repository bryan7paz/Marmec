"""Testes das correções da auditoria (fila, estado, JSON do LLM, prompt, crawler)."""

from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest
from core.fsutil import atomic_write_text
from core.llm.errors import (
    ProviderAuthError,
    ProviderNotFoundError,
    ProviderRateLimitError,
    ProviderUnavailableError,
    classify_exception,
)
from core.llm.providers import InvalidJSONError, parse_json_text
from processor.prompt_builder import LEMBRETE_FINAL, build_prompt


class TestAtomicWrite:
    def test_writes_utf8_and_leaves_no_temp(self, tmp_path):
        target = tmp_path / "fila.jsonl"
        atomic_write_text(target, '{"title": "Disposições gerais"}\n')
        assert "Disposições" in target.read_text(encoding="utf-8")
        assert [p.name for p in tmp_path.iterdir()] == ["fila.jsonl"]

    def test_failure_keeps_old_file(self, tmp_path):
        target = tmp_path / "estado.json"
        target.write_text("antigo", encoding="utf-8")
        with (
            patch("core.fsutil.os.replace", side_effect=OSError("disco cheio")),
            pytest.raises(OSError),
        ):
            atomic_write_text(target, "novo")
        assert target.read_text(encoding="utf-8") == "antigo"
        assert [p.name for p in tmp_path.iterdir()] == ["estado.json"]


class TestParseJsonRobusto:
    def test_texto_antes_e_depois(self):
        assert parse_json_text('Aqui está: {"a": 1} Espero ter ajudado.') == {"a": 1}

    def test_bloco_think(self):
        assert parse_json_text('<think>raciocinando {x}</think>{"a": 2}') == {"a": 2}

    def test_so_think_e_vazio(self):
        from core.llm.providers import EmptyResponseError

        with pytest.raises(EmptyResponseError):
            parse_json_text("<think>nada</think>")

    def test_continua_rejeitando_lixo(self):
        with pytest.raises(InvalidJSONError):
            parse_json_text("sem json nenhum")


class TestClassifyException:
    def test_usa_status_code_estruturado(self):
        exc = Exception("falhou")
        exc.status_code = 429
        assert isinstance(classify_exception(exc), ProviderRateLimitError)

    def test_usa_code_do_google(self):
        exc = Exception("falhou")
        exc.code = 404
        assert isinstance(classify_exception(exc), ProviderNotFoundError)

    def test_numero_solto_na_mensagem_nao_vira_http(self):
        # "450" aqui é a coluna do JSON, não um status HTTP
        err = classify_exception(Exception("erro de parse na coluna 450 do texto"))
        assert isinstance(err, ProviderUnavailableError)
        assert not isinstance(err, ProviderAuthError)

    @pytest.mark.parametrize(
        ("msg", "cls"),
        [
            ("404 NOT_FOUND. model missing", ProviderNotFoundError),
            ("Error code: 401 - invalid key", ProviderAuthError),
            ("HTTP/1.1 429 Too Many Requests", ProviderRateLimitError),
        ],
    )
    def test_formatos_reais_de_mensagem(self, msg, cls):
        assert isinstance(classify_exception(Exception(msg)), cls)


class TestPromptLongo:
    def test_documento_curto_intacto(self):
        _, user = build_prompt("texto curto")
        assert "texto curto" in user
        assert LEMBRETE_FINAL in user

    def test_documento_longo_mantem_inicio_e_fim(self):
        texto = "INICIO" + ("x" * 200_000) + "FIM"
        _, user = build_prompt(texto)
        assert "INICIO" in user
        assert "FIM" in user
        assert "omitidos por tamanho" in user
        assert len(user) < 70_000

    def test_lembrete_vem_depois_do_documento(self):
        _, user = build_prompt("DOC")
        assert user.index("DOC") < user.index("Lembrete final")


class TestProcessQueueCorrecoes:
    @staticmethod
    def _run(tmp_path, records, *, process_side_effect=None, row=None, db=None):
        from process_queue import process_queue

        q = tmp_path / "queue.jsonl"
        q.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        db = db or MagicMock()
        db.execute.return_value.all.return_value = []
        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue", return_value=records),
            patch(
                "process_queue.pipeline.process_record",
                side_effect=process_side_effect,
                return_value={},
            ),
            patch("process_queue.persistence.build_row", return_value=row or MagicMock()),
        ):
            saved = process_queue()
        return saved, q, db

    def test_rejeitado_vai_para_log(self, tmp_path):
        from processor.pipeline import DocumentoIgnoradoError

        rec = {"sha256": "s1", "title": "Escaneado", "url": "http://x/y.pdf"}
        saved, q, _ = self._run(
            tmp_path, [rec], process_side_effect=DocumentoIgnoradoError("sem texto")
        )
        assert saved == 0
        assert q.read_text(encoding="utf-8").strip() == ""
        log = (tmp_path / "rejected.jsonl").read_text(encoding="utf-8")
        assert "Escaneado" in log
        assert "sem texto" in log

    def test_falha_de_banco_mantem_na_fila_e_segue(self, tmp_path):
        db = MagicMock()
        db.commit.side_effect = RuntimeError("enum inválido")
        rec = {"sha256": "s2", "title": "Doc"}
        saved, q, db = self._run(tmp_path, [rec], db=db)
        assert saved == 0
        assert "s2" in q.read_text(encoding="utf-8")
        db.rollback.assert_called()

    def test_hash_repetido_na_fila_grava_uma_vez(self, tmp_path):
        recs = [{"sha256": "dup", "title": "A"}, {"sha256": "dup", "title": "A de novo"}]
        saved, q, _ = self._run(tmp_path, recs)
        assert saved == 1
        assert q.read_text(encoding="utf-8").strip() == ""

    def test_compactacao_preserva_acentos(self, tmp_path):
        from process_queue import _compact_queue

        q = tmp_path / "queue.jsonl"
        q.write_text(
            json.dumps({"sha256": "a", "title": "Revisão"}, ensure_ascii=False)
            + "\n"
            + json.dumps({"sha256": "b", "title": "Navegação"}, ensure_ascii=False)
            + "\n",
            encoding="utf-8",
        )
        with patch("process_queue.QUEUE_PATH", q):
            _compact_queue(["a"])
        assert "Navegação" in q.read_text(encoding="utf-8")


class TestEstadoDoPipeline:
    def test_start_zera_contagens_anteriores(self):
        from core.pipeline_state import PipelineState

        st = PipelineState()
        st.start()
        st.update(docs_persisted=7, crawl_stats={"kept": 3})
        st.finish(ok=True)
        st.start()
        snap = st.snapshot()
        st.finish(ok=True)  # não deixar o singleton "em execução" para outros testes
        assert snap["docs_persisted"] == 0
        assert snap["crawl_stats"] is None


class TestStorageResiliente:
    def test_estado_corrompido_nao_derruba_a_coleta(self, tmp_path, monkeypatch):
        from crawler import storage

        monkeypatch.setattr(storage, "STATE_DIR", tmp_path, raising=False)
        path = storage._state_path("fonte")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{quebrado", encoding="utf-8")
        assert storage.load_seen("fonte") == set()

    def test_save_seen_e_atomico(self, tmp_path, monkeypatch):
        from crawler import storage

        monkeypatch.setattr(storage, "STATE_DIR", tmp_path, raising=False)
        storage.save_seen("fonte", {"b", "a"})
        assert storage.load_seen("fonte") == {"a", "b"}
