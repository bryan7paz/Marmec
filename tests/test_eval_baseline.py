"""Tests for scripts/eval_baseline.py — avaliação contra gabarito (sem API real)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from openpyxl import Workbook
from scripts import eval_baseline as ev
from scripts.eval_baseline import (
    build_eval_config,
    load_baseline,
    load_manifest,
    normalize_field,
    print_report,
    resolve_expected,
    run_evaluation,
)

HEADERS = ["Norma", "Requisito", "Assunto", "Aplicação", "Status", "Entrada em vigor"]


def _make_baseline(path: Path, rows: list[tuple]) -> None:
    wb = Workbook()
    ws = wb.active
    ws.title = "Consolidado"
    ws.append(HEADERS)
    for row in rows:
        ws.append(row)
    # Aba que deve ser ignorada pelo importador/avaliação
    ws2 = wb.create_sheet("Plano de Ação")
    ws2.append(["Norma", "Requisito"])
    ws2.append(["IGNORAR", "X"])
    wb.save(path)


def _setup_eval(tmp_path: Path, rows: list[tuple], manifest_lines: list[str]):
    baseline = tmp_path / "gabarito.xlsx"
    _make_baseline(baseline, rows)
    eval_dir = tmp_path / "eval"
    eval_dir.mkdir()
    (eval_dir / "norma_a.pdf").write_bytes(b"%PDF-1.4 A")
    (eval_dir / "norma_b.html").write_bytes(b"<html>B</html>")
    (eval_dir / "norma_c.pdf").write_bytes(b"%PDF-1.4 C")
    manifest = eval_dir / "manifest.csv"
    manifest.write_text("\n".join(manifest_lines) + "\n", encoding="utf-8")
    return baseline, eval_dir, manifest


class TestLoadBaseline:
    def test_le_assunto_e_ignora_plano_de_acao(self, tmp_path):
        xlsx = tmp_path / "base.xlsx"
        _make_baseline(
            xlsx,
            [
                ["NORMA-A", "IMO", "SEG", "D", "R", "2026-01-10"],
                ["NORMA-B", "MTE", "TRI", "I", "N", "2026-02-01"],
            ],
        )
        entries = load_baseline(xlsx)
        assert len(entries) == 2
        assert entries[0]["norma"] == "NORMA-A"
        assert entries[0]["assunto"] == "SEG"
        assert entries[0]["entrada_em_vigor"] == "2026-01-10"
        assert entries[1]["aplicacao"] == "I"
        assert entries[1]["status"] == "N"

    def test_arquivo_inexistente(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_baseline(tmp_path / "nao_existe.xlsx")


class TestLoadManifest:
    def test_cabecalho_comentario_e_linhas(self, tmp_path):
        manifest = tmp_path / "manifest.csv"
        manifest.write_text(
            "arquivo;norma_esperada\n# comentario\n\na.pdf;NORMA-A\nsub/b.html;NORMA-B\n",
            encoding="utf-8",
        )
        rows = load_manifest(manifest)
        assert rows == [
            {"arquivo": "a.pdf", "norma_esperada": "NORMA-A"},
            {"arquivo": "sub/b.html", "norma_esperada": "NORMA-B"},
        ]

    def test_linha_invalida(self, tmp_path):
        manifest = tmp_path / "manifest.csv"
        manifest.write_text("arquivo;norma_esperada\nso_um_campo\n", encoding="utf-8")
        with pytest.raises(ValueError, match="linha 2"):
            load_manifest(manifest)

    def test_manifesto_inexistente(self, tmp_path):
        with pytest.raises(FileNotFoundError):
            load_manifest(tmp_path / "manifest.csv")


class TestNormalizeField:
    def test_texto(self):
        assert normalize_field("norma", "  Norma   A ") == normalize_field("norma", "norma a")
        assert normalize_field("requisito", None) is None

    def test_enums(self):
        assert normalize_field("aplicacao", "d") == "D"
        assert normalize_field("aplicacao", "Direta") == "D"
        assert normalize_field("aplicacao", "NP") == "NP"
        assert normalize_field("status", "Revisão") == "R"
        assert normalize_field("status", "nova versão") == "N"
        assert normalize_field("assunto", "seg") == "SEG"

    def test_data(self):
        assert normalize_field("entrada_em_vigor", "2026-01-10") == "2026-01-10"
        assert normalize_field("entrada_em_vigor", "10/01/2026") == "2026-01-10"
        assert normalize_field("entrada_em_vigor", "") is None


class TestResolveExpected:
    BASE = [
        {"norma": "NORMA-A - Título completo"},
        {"norma": "NORMA-B - Outra norma"},
    ]

    def test_exato(self):
        entry, err = resolve_expected(self.BASE, "norma-a - título completo")
        assert entry is self.BASE[0]
        assert err is None

    def test_prefixo_unico(self):
        entry, err = resolve_expected(self.BASE, "NORMA-A")
        assert entry is self.BASE[0]
        assert err is None

    def test_ausente(self):
        entry, err = resolve_expected(self.BASE, "NORMA-Z")
        assert entry is None
        assert "não encontrada" in err

    def test_ambiguo_por_prefixo(self):
        base = [{"norma": "NORMA-A 1"}, {"norma": "NORMA-A 2"}]
        entry, err = resolve_expected(base, "NORMA-A")
        assert entry is None
        assert "casou com 2" in err

    def test_duplicado_entre_abas_prefere_consolidado(self):
        mensal = {"norma": "NORMA-A - Título", "source_name": "janeiro26", "aplicacao": "I"}
        consolidado_novo = {
            "norma": "NORMA-A - Título",
            "source_name": "consolidado",
            "aplicacao": "D",
        }
        consolidado_antigo = {
            "norma": "NORMA-A - Título",
            "source_name": "consolidado",
            "aplicacao": "I",
        }
        base = [consolidado_novo, consolidado_antigo, mensal]
        entry, err = resolve_expected(base, "NORMA-A - Título")
        assert entry is consolidado_novo
        assert err is None

    def test_duplicado_somente_em_abas_mensais_continua_ambiguo(self):
        base = [
            {"norma": "NORMA-A - Título", "source_name": "janeiro26"},
            {"norma": "NORMA-A - Título", "source_name": "fevereiro26"},
        ]
        entry, err = resolve_expected(base, "NORMA-A - Título")
        assert entry is None
        assert "ambígua" in err

    def test_prefixo_repetido_em_abas_mensais_usa_consolidado(self):
        alvo = {"norma": "NORMA-A - Título", "source_name": "consolidado"}
        base = [
            alvo,
            {"norma": "NORMA-A - Título", "source_name": "janeiro26"},
            {"norma": "NORMA-A - Título", "source_name": "fevereiro26"},
        ]
        entry, err = resolve_expected(base, "NORMA-A")
        assert entry is alvo
        assert err is None


class TestBuildEvalConfig:
    def test_override_sem_mutar_original(self):
        base = {
            "active": "gemini",
            "providers": {"gemini": {"model": "gemini-x", "enabled": True}},
        }
        cfg = build_eval_config(base, provider="nvidia", model="modelo-nvidia")
        assert cfg["active"] == "nvidia"
        assert cfg["providers"]["nvidia"] == {"enabled": True, "model": "modelo-nvidia"}
        assert base["active"] == "gemini"
        assert "nvidia" not in base["providers"]

    def test_provedor_invalido(self):
        with pytest.raises(ValueError, match="inválido"):
            build_eval_config({}, provider="inexistente")


class TestRunEvaluation:
    def test_relatorio_com_acertos_divergencias_e_matriz(self, tmp_path):
        baseline, eval_dir, manifest = _setup_eval(
            tmp_path,
            [
                ["NORMA-A - Primeira", "IMO", "SEG", "D", "R", "2026-01-10"],
                ["NORMA-B - Segunda", "MTE", "TRI", "I", "N", "2026-02-01"],
                ["NORMA-C - Terceira", "AMP", "NAV", "NP", "R", "2026-03-01"],
            ],
            [
                "arquivo;norma_esperada",
                "norma_a.pdf;NORMA-A",
                "norma_b.html;NORMA-B - Segunda",
                "norma_c.pdf;NORMA-C - Terceira",
            ],
        )

        def fake_process(record):
            name = Path(record["local_path"]).name
            if name == "norma_a.pdf":
                return {
                    "norma": "NORMA-A - Primeira",
                    "requisito": "imo",  # difere só por caixa → deve contar acerto
                    "assunto": "SEG",
                    "aplicacao": "D",
                    "status": "R",
                    "entrada_em_vigor": "2026-01-10",
                }
            if name == "norma_b.html":
                return {
                    "norma": "NORMA-B - Segunda",
                    "requisito": "MTE",
                    "assunto": "TRI",
                    "aplicacao": "D",  # divergência: esperado I
                    "status": "R",  # divergência: esperado N
                    "entrada_em_vigor": "2026-02-01",
                }
            raise RuntimeError("PDF corrompido")

        out = tmp_path / "resultado.json"
        report = run_evaluation(
            baseline,
            eval_dir,
            manifest,
            provider="gemini",
            model="gemini-teste",
            output_path=out,
            process_fn=fake_process,
            use_llm_override=False,
        )

        assert report["documentos_avaliados"] == 3
        assert report["total_manifesto"] == 3
        assert report["provider"] == "gemini"
        assert report["model"] == "gemini-teste"

        # Campo sem divergência em A/B: 2 acertos de 3 (C falhou)
        assert report["por_campo"]["norma"] == {
            "total": 3,
            "acertos": 2,
            "erros": 1,
            "acuracia": 0.6667,
        }
        # requisito: A(imo) e B(MTE) acertam; C falha
        assert report["por_campo"]["requisito"]["acertos"] == 2
        assert report["por_campo"]["requisito"]["total"] == 3
        # aplicacao: A D ok, B I→D errado, C falha → 1/3
        assert report["por_campo"]["aplicacao"]["acertos"] == 1
        assert report["por_campo"]["aplicacao"]["total"] == 3
        # status: A R ok, B N→R errado, C falha → 1/3
        assert report["por_campo"]["status"]["acertos"] == 1
        # entrada_em_vigor: A e B ok; C falha → 2/3
        assert report["por_campo"]["entrada_em_vigor"]["acertos"] == 2

        matrix = report["matriz_confusao_aplicacao"]
        assert matrix["D"] == {"D": 1}
        assert matrix["I"] == {"D": 1}
        assert matrix["NP"] == {"(vazio/inválido)": 1}

        # C falhou: divergência registrada para cada campo com gabarito
        c_divs = [d for d in report["divergencias"] if d["arquivo"] == "norma_c.pdf"]
        assert {d["campo"] for d in c_divs} == set(ev.FIELDS)
        assert all(d["obtido"] is None for d in c_divs)

        # B: aplicacao e status divergentes
        b_divs = {d["campo"]: d for d in report["divergencias"] if d["arquivo"] == "norma_b.html"}
        assert set(b_divs) == {"aplicacao", "status"}
        assert b_divs["aplicacao"]["esperado"] == "I"
        assert b_divs["aplicacao"]["obtido"] == "D"

        assert report["erros"] == [
            {
                "arquivo": "norma_c.pdf",
                "norma_esperada": "NORMA-C - Terceira",
                "erro": "RuntimeError: PDF corrompido",
            }
        ]

        saved = json.loads(out.read_text(encoding="utf-8"))
        assert "_output_path" not in saved
        assert saved["por_campo"]["norma"]["total"] == 3
        assert saved["matriz_confusao_aplicacao"]["I"] == {"D": 1}
        assert len(saved["divergencias"]) == len(report["divergencias"])

    def test_manifesto_sem_gabarito_e_arquivo_ausente_viram_erros(self, tmp_path):
        baseline, eval_dir, manifest = _setup_eval(
            tmp_path,
            [["NORMA-A", "IMO", "SEG", "D", "R", "2026-01-10"]],
            [
                "arquivo;norma_esperada",
                "sumiu.pdf;NORMA-A",
                "norma_a.pdf;NORMA-INEXISTENTE",
            ],
        )

        def fake_process(record):
            raise AssertionError("não deveria processar arquivo inexistente/sem gabarito")

        report = run_evaluation(
            baseline,
            eval_dir,
            manifest,
            output_path=tmp_path / "r.json",
            process_fn=fake_process,
            use_llm_override=False,
        )
        assert report["documentos_avaliados"] == 0
        assert len(report["erros"]) == 2
        assert "não encontrado" in report["erros"][0]["erro"]
        assert "não encontrada no gabarito" in report["erros"][1]["erro"]
        assert report["por_campo"]["norma"]["total"] == 0
        assert report["por_campo"]["norma"]["acuracia"] is None

    def test_erro_processamento_conta_como_erro_no_campo(self, tmp_path):
        baseline, eval_dir, manifest = _setup_eval(
            tmp_path,
            [["NORMA-A", "IMO", "SEG", "D", "R", "2026-01-10"]],
            ["arquivo;norma_esperada", "norma_a.pdf;NORMA-A"],
        )

        def fake_process(record):
            raise RuntimeError("falhou")

        report = run_evaluation(
            baseline,
            eval_dir,
            manifest,
            output_path=tmp_path / "r.json",
            process_fn=fake_process,
            use_llm_override=False,
        )
        for field in ev.FIELDS:
            assert report["por_campo"][field]["erros"] == 1

    def test_main_imprime_e_salva_json(self, tmp_path, monkeypatch, capsys):
        baseline, eval_dir, manifest = _setup_eval(
            tmp_path,
            [["NORMA-A", "IMO", "SEG", "D", "R", "2026-01-10"]],
            ["arquivo;norma_esperada", "norma_a.pdf;NORMA-A"],
        )
        expected = {
            "norma": "NORMA-A",
            "requisito": "IMO",
            "assunto": "SEG",
            "aplicacao": "D",
            "status": "R",
            "entrada_em_vigor": "2026-01-10",
        }
        monkeypatch.setattr(ev, "process_record", lambda record: dict(expected))
        out = tmp_path / "saida.json"

        rc = ev.main(
            [
                "--baseline",
                str(baseline),
                "--eval-dir",
                str(eval_dir),
                "--manifest",
                str(manifest),
                "--output",
                str(out),
            ]
        )

        assert rc == 0
        stdout = capsys.readouterr().out
        assert "Acerto por campo" in stdout
        assert "norma" in stdout
        assert "100.0%" in stdout
        assert "Matriz de confusão" in stdout
        saved = json.loads(out.read_text(encoding="utf-8"))
        assert saved["por_campo"]["aplicacao"]["acuracia"] == 1.0
        assert saved["divergencias"] == []

    def test_main_erro_arquivo_inexistente(self, tmp_path, capsys):
        rc = ev.main(
            [
                "--baseline",
                str(tmp_path / "nao.xlsx"),
                "--eval-dir",
                str(tmp_path),
            ]
        )
        assert rc == 2
        assert "Erro:" in capsys.readouterr().err


class TestLlmOverride:
    def test_override_injeta_config_temporaria_e_provider_sem_fallback(self, tmp_path, monkeypatch):
        import processor.pipeline as pp
        from core import llm_providers

        captured: dict = {}

        def fake_gateway(system_prompt, user_prompt, *, provider_id=None, allow_fallback=True):
            captured.update(
                system=system_prompt,
                user=user_prompt,
                provider_id=provider_id,
                allow_fallback=allow_fallback,
            )
            return {"ok": True}

        real_cfg = tmp_path / "llm.yaml"
        real_cfg.write_text(
            "active: gemini\nproviders:\n  gemini:\n    enabled: true\n    model: gemini-x\n",
            encoding="utf-8",
        )
        monkeypatch.setattr(llm_providers, "CONFIG_PATH", real_cfg)
        monkeypatch.setattr(llm_providers, "generate_structured", fake_gateway)
        original_pipeline_generate = pp.generate_structured

        with ev.llm_override(provider="nvidia", model="modelo-n"):
            # config temporária está ativa e original permanece intacta
            assert real_cfg != llm_providers.CONFIG_PATH
            temp_cfg = llm_providers.CONFIG_PATH.read_text(encoding="utf-8")
            assert "nvidia" in temp_cfg
            assert "modelo-n" in temp_cfg
            result = pp.generate_structured("sys", "usr")

        assert result == {"ok": True}
        assert captured == {
            "system": "sys",
            "user": "usr",
            "provider_id": "nvidia",
            "allow_fallback": False,
        }
        assert pp.generate_structured is original_pipeline_generate
        assert "gemini-x" in real_cfg.read_text(encoding="utf-8")

    def test_print_report_sem_dados(self, capsys):
        report = {
            "provider": "config",
            "model": "config",
            "total_manifesto": 0,
            "documentos_avaliados": 0,
            "total_gabarito": 0,
            "por_campo": {
                f: {"total": 0, "acertos": 0, "erros": 0, "acuracia": None} for f in ev.FIELDS
            },
            "matriz_confusao_aplicacao": {},
            "divergencias": [],
            "erros": [],
        }
        print_report(report)
        out = capsys.readouterr().out
        assert "(sem dados)" in out
        assert "n/a (sem gabarito)" in out
