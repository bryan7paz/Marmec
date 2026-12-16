"""Tests for process_queue.py — queue processing."""

from __future__ import annotations

import contextlib
import json
from unittest.mock import MagicMock, patch

import pytest
from core.llm.errors import (
    ProviderAuthError,
    ProviderBadRequestError,
    ProviderConfigError,
    ProviderNotFoundError,
    ProviderUnavailableError,
)
from core.pipeline_state import pipeline_state
from process_queue import _compact_queue, process_queue
from processor.pipeline import DocumentoIgnoradoError


class TestCompactQueue:
    def test_removes_processed(self, tmp_path):
        q = tmp_path / "queue.jsonl"
        q.write_text(
            json.dumps({"sha256": "aaa", "title": "doc1"})
            + "\n"
            + json.dumps({"sha256": "bbb", "title": "doc2"})
            + "\n"
            + json.dumps({"sha256": "ccc", "title": "doc3"})
            + "\n"
        )
        with patch("process_queue.QUEUE_PATH", q):
            _compact_queue(["aaa", "ccc"])
            lines = q.read_text().strip().split("\n")
            assert len(lines) == 1
            assert json.loads(lines[0])["sha256"] == "bbb"

    def test_empty_processed(self, tmp_path):
        q = tmp_path / "queue.jsonl"
        q.write_text(json.dumps({"sha256": "aaa"}) + "\n")
        with patch("process_queue.QUEUE_PATH", q):
            _compact_queue([])
            lines = q.read_text().strip().split("\n")
            assert len(lines) == 1

    def test_no_file(self, tmp_path):
        q = tmp_path / "nonexistent.jsonl"
        with patch("process_queue.QUEUE_PATH", q), contextlib.suppress(FileNotFoundError):
            _compact_queue(["aaa"])


class TestDocumentoIgnorado:
    """Documento de qualidade ruim sai da fila; erro transitório fica."""

    @staticmethod
    def _mock_db():
        db = MagicMock()
        db.execute.return_value.all.return_value = []
        return db

    def test_junk_removed_from_queue(self, tmp_path):
        q = tmp_path / "queue.jsonl"
        q.write_text(json.dumps({"sha256": "junk", "title": "pagina 404"}) + "\n")
        db = self._mock_db()

        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue") as mock_read,
            patch(
                "process_queue.pipeline.process_record",
                side_effect=DocumentoIgnoradoError("sem norma"),
            ),
        ):
            mock_read.return_value = [{"sha256": "junk", "title": "pagina 404"}]
            saved = process_queue()

        assert saved == 0
        assert q.read_text().strip() == ""  # descartado da fila

    def test_transient_error_stays_in_queue(self, tmp_path):
        q = tmp_path / "queue.jsonl"
        q.write_text(json.dumps({"sha256": "tmp", "title": "doc"}) + "\n")
        db = self._mock_db()

        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue") as mock_read,
            patch(
                "process_queue.pipeline.process_record",
                side_effect=RuntimeError("cota excedida"),
            ),
        ):
            mock_read.return_value = [{"sha256": "tmp", "title": "doc"}]
            saved = process_queue()

        assert saved == 0
        assert "tmp" in q.read_text()  # mantido para retry

    def _assert_kept(self, tmp_path, exc):
        q = tmp_path / "queue.jsonl"
        q.write_text(json.dumps({"sha256": "keep", "title": "doc"}) + "\n")
        db = self._mock_db()

        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue") as mock_read,
            patch("process_queue.pipeline.process_record", side_effect=exc),
        ):
            mock_read.return_value = [{"sha256": "keep", "title": "doc"}]
            saved = process_queue()

        assert saved == 0
        assert "keep" in q.read_text()  # NÃO pode ser descartado

    def test_llm_unavailable_503_keeps_item(self, tmp_path):
        self._assert_kept(
            tmp_path,
            ProviderUnavailableError("503 UNAVAILABLE", provider="gemini", status_code=503),
        )

    def test_llm_model_not_found_404_keeps_item(self, tmp_path):
        self._assert_kept(
            tmp_path,
            ProviderNotFoundError("404 NOT_FOUND", provider="gemini", status_code=404),
        )


class TestFatalProviderErrors:
    """Erro de configuração interrompe a fila e preserva todos os documentos."""

    @staticmethod
    def _mock_db():
        db = MagicMock()
        db.execute.return_value.all.return_value = []
        return db

    @pytest.mark.parametrize(
        "exc",
        [
            ProviderConfigError("API key não configurada", provider="gemini"),
            ProviderAuthError("401 chave inválida", provider="gemini", status_code=401),
            ProviderNotFoundError("404 modelo inexistente", provider="gemini", status_code=404),
            ProviderBadRequestError("400 schema rejeitado", provider="gemini", status_code=400),
        ],
    )
    def test_fatal_error_stops_queue_and_keeps_remaining(self, tmp_path, exc):
        pipeline_state._reset()
        q = tmp_path / "queue.jsonl"
        records = [
            {"sha256": "doc1", "title": "primeiro"},
            {"sha256": "doc2", "title": "segundo"},
            {"sha256": "doc3", "title": "terceiro"},
        ]
        q.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        db = self._mock_db()

        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue", return_value=records),
            patch("process_queue.pipeline.process_record", side_effect=exc) as mock_process,
        ):
            saved = process_queue()

        assert saved == 0
        assert mock_process.call_count == 1  # não tenta os próximos um por um
        remaining = [json.loads(line)["sha256"] for line in q.read_text().splitlines() if line]
        assert remaining == ["doc1", "doc2", "doc3"]  # fila preservada

        errors = pipeline_state.snapshot()["errors"]
        assert len(errors) == 1
        assert "gemini" in errors[0]
        assert str(exc) in errors[0]
        assert type(exc).__name__ in errors[0]

    def test_transient_error_continues_with_next_document(self, tmp_path):
        pipeline_state._reset()
        q = tmp_path / "queue.jsonl"
        records = [
            {"sha256": "a", "title": "doc a"},
            {"sha256": "b", "title": "doc b"},
        ]
        q.write_text("".join(json.dumps(r) + "\n" for r in records), encoding="utf-8")
        db = self._mock_db()

        with (
            patch("process_queue.QUEUE_PATH", q),
            patch("process_queue.Base"),
            patch("process_queue.SessionLocal", return_value=db),
            patch("process_queue.pipeline.read_queue", return_value=records),
            patch(
                "process_queue.pipeline.process_record",
                side_effect=[
                    ProviderUnavailableError("503", provider="gemini", status_code=503),
                    DocumentoIgnoradoError("sem norma"),
                ],
            ) as mock_process,
        ):
            saved = process_queue()

        assert saved == 0
        assert mock_process.call_count == 2  # seguiu para o próximo
        remaining = [json.loads(line)["sha256"] for line in q.read_text().splitlines() if line]
        assert remaining == ["a"]  # 'a' fica; 'b' (qualidade) sai
        assert pipeline_state.snapshot()["errors"] == []

