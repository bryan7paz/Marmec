"""Tests for processor/normalizer.py â€” validaÃ§ão por campo, sem mascarar erros."""

from __future__ import annotations

from processor.normalizer import normalize, validate_schema


class TestNormalize:
    def test_valid_full(self):
        raw = {
            "norma": "MMC-169",
            "assunto": "COM",
            "aplicacao": "D",
            "status": "R",
        }
        r, issues = normalize(raw)
        assert r.norma == "MMC-169"
        assert r.assunto == "COM"
        assert r.aplicacao == "D"
        assert r.status == "R"
        assert issues == []

    def test_invalid_assunto_only_that_field_is_none(self):
        """Campo invÃ¡lido vira None + issue â€” campos VÃLIDOS são preservados."""
        raw = {"norma": "X", "assunto": "INVALIDO", "aplicacao": "D", "status": "R"}
        r, issues = normalize(raw)
        assert r.assunto is None
        assert r.aplicacao == "D"  # preservado (não dropa mais tudo junto)
        assert r.status == "R"
        assert len(issues) == 1
        assert issues[0].field == "assunto"

    def test_invalid_aplicacao_dropped_with_issue(self):
        raw = {"norma": "X", "assunto": "SEG", "aplicacao": "ZZZ"}
        r, issues = normalize(raw)
        assert r.aplicacao is None
        assert r.assunto == "SEG"
        assert len(issues) == 1
        assert issues[0].field == "aplicacao"

    def test_empty_dict(self):
        r, issues = normalize({})
        assert r.norma is None
        assert r.aplicacao is None
        assert issues == []

    def test_np_clears_action(self):
        """Regra dura do prompt: NP implica acao_sugerida = null."""
        raw = {"aplicacao": "NP", "assunto": "CON", "acao_sugerida": "Notificar equipe"}
        r, issues = normalize(raw)
        assert r.aplicacao == "NP"
        assert r.acao_sugerida is None
        assert issues == []

    def test_np_lowercase_also_clears_action(self):
        raw = {"aplicacao": "np", "assunto": "CON", "acao_sugerida": "Notificar equipe"}
        r, issues = normalize(raw)
        assert r.aplicacao == "NP"
        assert r.acao_sugerida is None
        assert issues == []

    def test_list_field_becomes_text(self):
        raw = {"norma": "X", "itens_modificados": ["Item 1", "Item 2"]}
        r, issues = normalize(raw)
        assert r.itens_modificados == "Item 1; Item 2"
        assert issues == []

    def test_list_of_scalars_becomes_text(self):
        raw = {"norma": "X", "acao_sugerida": ["Revisar", 2024]}
        r, issues = normalize(raw)
        assert r.acao_sugerida == "Revisar; 2024"
        assert issues == []

    def test_list_with_none_skips_none(self):
        raw = {"norma": "X", "itens_modificados": ["Item 1", None, " ", "Item 2"]}
        r, issues = normalize(raw)
        assert r.itens_modificados == "Item 1; Item 2"
        assert issues == []


class TestEnumAliases:
    """VariaÃ§Ãµes do histÃ³rico da planilha devem ser mapeadas para o cÃ³digo."""

    def test_status_revisao_alias(self):
        r, issues = normalize({"norma": "X", "status": "Revisão"})
        assert r.status == "R"
        assert issues == []

    def test_status_novo_alias(self):
        r, issues = normalize({"norma": "X", "status": "Novo"})
        assert r.status == "N"
        assert issues == []

    def test_status_prefixo_sigla(self):
        r, issues = normalize({"norma": "X", "status": "R - Revisão"})
        assert r.status == "R"
        assert issues == []

    def test_assunto_lowercase(self):
        r, issues = normalize({"norma": "X", "assunto": "seg"})
        assert r.assunto == "SEG"
        assert issues == []


class TestDates:
    def test_iso_passthrough(self):
        r, issues = normalize({"norma": "X", "data_publicacao": "2024-05-10"})
        assert r.data_publicacao == "2024-05-10"
        assert issues == []

    def test_br_format(self):
        r, issues = normalize({"norma": "X", "data_publicacao": "10/05/2024"})
        assert r.data_publicacao == "2024-05-10"
        assert issues == []

    def test_invalid_date_issue_not_crash(self):
        r, issues = normalize({"norma": "X", "data_publicacao": "não é data"})
        assert r.data_publicacao is None
        assert len(issues) == 1
        assert issues[0].field == "data_publicacao"


class TestValidateSchema:
    def test_ok(self):
        ok, issues = validate_schema({"norma": "X", "status": "R"})
        assert ok is True
        assert issues == []

    def test_bad_enum(self):
        ok, issues = validate_schema({"norma": "X", "status": "ZZZ"})
        assert ok is False
        assert issues[0].field == "status"


class TestAssuntoPorExtenso:
    """O LLM às vezes devolve o nome do assunto em vez da sigla."""

    def test_nomes_por_extenso(self):
        casos = {
            "Construção naval": "CON",
            "Convenções gerais da IMO": "IMO",
            "Combate a incêndio": "INC",
            "Comunicação / Rádio": "COM",
            "Navegação": "NAV",
            "Tripulação / Certificação": "TRI",
            "Meio ambiente": "AMB",
            "Naufrágio / Salvamento": "NAU",
            "Segurança": "SEG",
        }
        for texto, sigla in casos.items():
            r, issues = normalize({"norma": "X", "assunto": texto})
            assert r.assunto == sigla, texto
            assert not issues

    def test_sigla_dentro_de_palavra_nao_vale(self):
        r, issues = normalize({"norma": "X", "assunto": "Convenção qualquer"})
        assert r.assunto is None
        assert issues
