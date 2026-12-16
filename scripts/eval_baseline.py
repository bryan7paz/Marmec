r"""Avaliação da classificação por IA contra o gabarito da equipe.

Lê o ``Acompanhamento Normativo Completo.xlsx`` (mesmo layout usado por
``processor/spreadsheet_import.py``) e uma pasta de documentos (``data/eval``)
com um manifesto CSV ``arquivo;norma_esperada``. Para cada arquivo:

    process_record(record)  ->  compara campo a campo com o gabarito

Campos comparados: norma, requisito, assunto, aplicacao, status e
entrada_em_vigor. Gera acerto por campo, matriz de confusão de ``aplicacao``,
lista de divergências (esperado x obtido) e salva tudo em JSON.

Uso:
    .\.venv\Scripts\python.exe scripts\eval_baseline.py \
        --baseline "data/baseline/Acompanhamento Normativo Completo.xlsx" \
        --eval-dir data/eval \
        --provider gemini --model gemini-3.5-flash \
        --output data/eval/resultado_avaliacao.json

O manifesto CSV deve ter o cabeçalho ``arquivo;norma_esperada``; caminhos de
``arquivo`` são relativos à pasta do manifesto.
"""

from __future__ import annotations

import argparse
import copy
import csv
import hashlib
import json
import re
import sys
import tempfile
import unicodedata
from collections.abc import Callable
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import yaml  # noqa: E402
from openpyxl import load_workbook  # noqa: E402
from processor.pipeline import process_record  # noqa: E402
from processor.spreadsheet_import import _import_sheet, _to_iso_date  # noqa: E402

FIELDS = ("norma", "requisito", "assunto", "aplicacao", "status", "entrada_em_vigor")
ENUM_FIELDS = {"assunto", "aplicacao", "status"}
SKIP_SHEETS = {"plano de ação"}

DEFAULT_BASELINE = Path("data/baseline/Acompanhamento Normativo Completo.xlsx")
DEFAULT_EVAL_DIR = Path("data/eval")

_APLICACAO_ALIASES = {
    "d": "D",
    "direta": "D",
    "acao direta": "D",
    "i": "I",
    "indireta": "I",
    "acao indireta": "I",
    "np": "NP",
    "nao pertinente": "NP",
}
_STATUS_ALIASES = {
    "r": "R",
    "revisao": "R",
    "n": "N",
    "novo": "N",
    "nova": "N",
    "nova versao": "N",
}


def _fold(text: str) -> str:
    nfd = unicodedata.normalize("NFD", text.casefold())
    return "".join(c for c in nfd if not unicodedata.combining(c))


def _norm_text(value: Any) -> str | None:
    if value is None:
        return None
    s = re.sub(r"\s+", " ", str(value)).strip()
    if not s:
        return None
    return _fold(s)


def _norm_enum(field: str, value: Any) -> str | None:
    if value is None:
        return None
    s = str(value).strip()
    if not s:
        return None
    key = _fold(s)
    if field == "aplicacao":
        if key in _APLICACAO_ALIASES:
            return _APLICACAO_ALIASES[key]
        m = re.match(r"^(np|d|i)\b", key)
        if m:
            return _APLICACAO_ALIASES[m.group(1)]
    elif field == "status":
        if key in _STATUS_ALIASES:
            return _STATUS_ALIASES[key]
        m = re.match(r"^(r|n)\b", key)
        if m:
            return _STATUS_ALIASES[m.group(1)]
    # assunto: sigla (ex.: SEG) ou texto livre; comparação canônica
    return s.upper()


def normalize_field(field: str, value: Any) -> Any:
    """Normaliza um valor para comparação (texto, enum ou data)."""
    if field in ENUM_FIELDS:
        return _norm_enum(field, value)
    if field == "entrada_em_vigor":
        if value is None or not str(value).strip():
            return None
        return _to_iso_date(value)
    return _norm_text(value)


def load_baseline(path: Path) -> list[dict[str, Any]]:
    """Carrega as linhas do XLSX (mesmas abas/colunas do importador)."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Planilha de gabarito não encontrada: {path}")
    wb = load_workbook(path, read_only=True, data_only=True)
    entries: list[dict[str, Any]] = []
    try:
        for name in wb.sheetnames:
            if name.lower() in SKIP_SHEETS:
                continue
            entries.extend(_import_sheet(name.lower(), wb[name]))
    finally:
        wb.close()
    return entries


def load_manifest(path: Path) -> list[dict[str, str]]:
    """Lê o CSV ``arquivo;norma_esperada`` (aceita cabeçalho e comentários)."""
    path = Path(path)
    if not path.exists():
        raise FileNotFoundError(f"Manifesto não encontrado: {path}")
    rows: list[dict[str, str]] = []
    with path.open(encoding="utf-8-sig", newline="") as fh:
        reader = csv.reader(fh, delimiter=";")
        for line_no, raw in enumerate(reader, start=1):
            if not raw or all(not str(c).strip() for c in raw):
                continue
            cells = [str(c).strip() for c in raw]
            if cells[0].startswith("#"):
                continue
            low = [c.casefold() for c in cells]
            if line_no == 1 and low[0] in ("arquivo", "file", "documento"):
                continue
            if len(cells) < 2 or not cells[0] or not cells[1]:
                raise ValueError(
                    f"Manifesto inválido na linha {line_no}: esperado 'arquivo;norma_esperada'"
                )
            rows.append({"arquivo": cells[0], "norma_esperada": cells[1]})
    return rows


def resolve_expected(
    baseline: list[dict[str, Any]], norma_esperada: str
) -> tuple[dict[str, Any] | None, str | None]:
    """Encontra a linha do gabarito correspondente à norma do manifesto.

    Primeiro tenta igualdade canônica; depois aceita correspondência única por
    prefixo/trecho (ex.: manifesto traz o código curto e o XLSX o título todo).
    """
    target = _norm_text(norma_esperada)
    if not target:
        return None, "norma_esperada vazia"
    exact = [e for e in baseline if _norm_text(e.get("norma")) == target]
    if len(exact) == 1:
        return exact[0], None
    if len(exact) > 1:
        # O mesmo normativo aparece em várias abas (Consolidado + mensais) e,
        # às vezes, em meses diferentes no próprio Consolidado. O Consolidado
        # é a fonte mais recente (linhas do mais novo para o mais antigo):
        # prioriza-o e usa a primeira ocorrência.
        consolidado = [
            e for e in exact if str(e.get("source_name") or "").strip().casefold() == "consolidado"
        ]
        if consolidado:
            return consolidado[0], None
        return None, f"norma_esperada '{norma_esperada}' ambígua no gabarito ({len(exact)} linhas)"

    partial = []
    for entry in baseline:
        candidate = _norm_text(entry.get("norma")) or ""
        if not candidate:
            continue
        if candidate.startswith(target) or target.startswith(candidate):
            partial.append(entry)
    consolidado_partial = [
        e for e in partial if str(e.get("source_name") or "").strip().casefold() == "consolidado"
    ]
    if len(partial) == 1:
        return partial[0], None
    if consolidado_partial:
        # Várias abas mensais repetem o prefixo; o Consolidado desempata
        # desde que aponte para um único normativo.
        distinct = {_norm_text(e.get("norma")) for e in consolidado_partial}
        if len(distinct) == 1:
            return consolidado_partial[0], None
    if len(partial) > 1:
        return None, (
            f"norma_esperada '{norma_esperada}' casou com {len(partial)} linhas do gabarito"
        )
    return None, f"norma '{norma_esperada}' não encontrada no gabarito"


def build_eval_config(
    base_cfg: dict[str, Any], provider: str | None = None, model: str | None = None
) -> dict[str, Any]:
    """Config efetiva para avaliação (não altera config/llm.yaml em disco)."""
    from core.llm.providers import PROVIDER_CLASSES

    cfg = copy.deepcopy(base_cfg or {})
    selected = provider or cfg.get("active", "gemini")
    if selected not in PROVIDER_CLASSES:
        raise ValueError(
            f"Provedor '{selected}' inválido para avaliação; use um de: "
            f"{', '.join(sorted(PROVIDER_CLASSES))}"
        )
    cfg["active"] = selected
    providers = cfg.setdefault("providers", {})
    p_cfg = providers.setdefault(selected, {})
    p_cfg["enabled"] = True
    if model:
        p_cfg["model"] = model
    return cfg


@contextmanager
def llm_override(provider: str | None = None, model: str | None = None):
    """Força provedor/modelo na avaliação, sem fallback e sem tocar no YAML real."""
    if not provider and not model:
        yield
        return

    from core.llm_providers import CONFIG_PATH
    from core.llm_providers import generate_structured as gateway_generate

    base_cfg: dict[str, Any] = {}
    if Path(CONFIG_PATH).exists():
        with open(CONFIG_PATH, encoding="utf-8") as fh:
            base_cfg = yaml.safe_load(fh) or {}
    cfg = build_eval_config(base_cfg, provider, model)
    selected = cfg["active"]

    with tempfile.TemporaryDirectory(prefix="marmec-eval-") as tmp:
        temp_cfg = Path(tmp) / "llm.yaml"
        temp_cfg.write_text(
            yaml.safe_dump(cfg, sort_keys=False, allow_unicode=True), encoding="utf-8"
        )

        def _generate(system_prompt: str, user_prompt: str) -> dict[str, Any]:
            return gateway_generate(
                system_prompt,
                user_prompt,
                provider_id=selected,
                allow_fallback=False,
            )

        with (
            patch("core.llm_providers.CONFIG_PATH", temp_cfg),
            patch("processor.pipeline.generate_structured", _generate),
        ):
            yield


def _record_for(file_path: Path) -> dict[str, Any]:
    data = file_path.read_bytes()
    suffix = file_path.suffix.lower()
    return {
        "local_path": str(file_path),
        "content_type": "pdf" if suffix == ".pdf" else "html",
        "url": file_path.resolve().as_uri(),
        "title": file_path.name,
        "source_id": "eval",
        "source_name": "eval",
        "sha256": hashlib.sha256(data).hexdigest(),
    }


def run_evaluation(
    baseline_path: Path = DEFAULT_BASELINE,
    eval_dir: Path = DEFAULT_EVAL_DIR,
    manifest_path: Path | None = None,
    *,
    provider: str | None = None,
    model: str | None = None,
    output_path: Path | None = None,
    process_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    use_llm_override: bool = True,
) -> dict[str, Any]:
    """Executa a avaliação e devolve o relatório (também salvo em JSON)."""
    baseline_path = Path(baseline_path)
    eval_dir = Path(eval_dir)
    manifest_path = Path(manifest_path) if manifest_path else eval_dir / "manifest.csv"
    if not eval_dir.exists():
        raise FileNotFoundError(f"Pasta de avaliação não encontrada: {eval_dir}")

    baseline = load_baseline(baseline_path)
    manifest = load_manifest(manifest_path)
    # Arquivos do manifesto são relativos à pasta do manifesto
    manifest_dir = manifest_path.parent
    fn = process_fn or process_record

    por_campo: dict[str, dict[str, Any]] = {
        f: {"total": 0, "acertos": 0, "erros": 0, "acuracia": None} for f in FIELDS
    }
    matriz: dict[str, dict[str, int]] = {}
    divergencias: list[dict[str, Any]] = []
    erros: list[dict[str, Any]] = []
    avaliados = 0

    def _evaluate() -> None:
        nonlocal avaliados
        for row in manifest:
            arquivo = row["arquivo"]
            norma_esperada = row["norma_esperada"]
            file_path = Path(arquivo)
            if not file_path.is_absolute():
                file_path = manifest_dir / file_path

            expected_entry, match_error = resolve_expected(baseline, norma_esperada)
            if expected_entry is None:
                erros.append(
                    {
                        "arquivo": arquivo,
                        "norma_esperada": norma_esperada,
                        "erro": f"gabarito: {match_error}",
                    }
                )
                continue
            if not file_path.exists():
                erros.append(
                    {
                        "arquivo": arquivo,
                        "norma_esperada": norma_esperada,
                        "erro": f"arquivo não encontrado: {file_path}",
                    }
                )
                continue

            avaliados += 1
            result: dict[str, Any] | None = None
            error_msg: str | None = None
            try:
                result = fn(_record_for(file_path))
            except Exception as exc:  # falha de processamento conta como erro no campo
                error_msg = f"{type(exc).__name__}: {str(exc)[:300]}"
                erros.append(
                    {
                        "arquivo": arquivo,
                        "norma_esperada": norma_esperada,
                        "erro": error_msg,
                    }
                )

            for field in FIELDS:
                expected_raw = expected_entry.get(field)
                expected = normalize_field(field, expected_raw)
                if expected in (None, ""):
                    continue  # campo sem gabarito preenchido
                obtained_raw = result.get(field) if result is not None else None
                obtained = normalize_field(field, obtained_raw)
                stats = por_campo[field]
                stats["total"] += 1
                if expected == obtained:
                    stats["acertos"] += 1
                else:
                    stats["erros"] += 1
                    divergencias.append(
                        {
                            "arquivo": arquivo,
                            "norma_esperada": norma_esperada,
                            "campo": field,
                            "esperado": expected_raw,
                            "obtido": obtained_raw,
                        }
                    )

            expected_aplic = normalize_field("aplicacao", expected_entry.get("aplicacao"))
            if expected_aplic not in (None, ""):
                obtained_aplic = (
                    normalize_field("aplicacao", result.get("aplicacao"))
                    if result is not None
                    else None
                )
                label = obtained_aplic if obtained_aplic in ("D", "I", "NP") else "(vazio/inválido)"
                row_matrix = matriz.setdefault(expected_aplic, {})
                row_matrix[label] = row_matrix.get(label, 0) + 1

    if use_llm_override and (provider or model):
        with llm_override(provider, model):
            _evaluate()
    else:
        _evaluate()

    for stats in por_campo.values():
        total = stats["total"]
        stats["acuracia"] = round(stats["acertos"] / total, 4) if total else None

    report = {
        "gerado_em": datetime.now(UTC).isoformat(),
        "provider": provider or "config",
        "model": model or "config",
        "baseline": str(baseline_path),
        "eval_dir": str(eval_dir),
        "manifest": str(manifest_path),
        "total_gabarito": len(baseline),
        "total_manifesto": len(manifest),
        "documentos_avaliados": avaliados,
        "por_campo": por_campo,
        "matriz_confusao_aplicacao": {
            exp: dict(sorted(obs.items())) for exp, obs in sorted(matriz.items())
        },
        "divergencias": divergencias,
        "erros": erros,
    }

    out = Path(output_path) if output_path else eval_dir / "resultado_avaliacao.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    report["_output_path"] = str(out)
    return report


def print_report(report: dict[str, Any]) -> None:
    """Imprime resumo legível: acerto por campo, matriz e divergências."""
    print("=== Avaliação contra o gabarito ===")
    print(f"Provedor: {report['provider']} | Modelo: {report['model']}")
    print(
        f"Manifesto: {report['total_manifesto']} documento(s) | "
        f"Avaliados: {report['documentos_avaliados']} | "
        f"Gabarito: {report['total_gabarito']} linha(s)"
    )

    print("\n-- Acerto por campo --")
    for field in FIELDS:
        stats = report["por_campo"][field]
        acc = stats["acuracia"]
        acc_txt = f"{acc * 100:.1f}%" if acc is not None else "n/a (sem gabarito)"
        print(
            f"  {field:18s} {stats['acertos']:3d}/{stats['total']:<3d} "
            f"({acc_txt}) erros={stats['erros']}"
        )

    print("\n-- Matriz de confusão (aplicacao) --")
    matrix = report["matriz_confusao_aplicacao"]
    if not matrix:
        print("  (sem dados)")
    for expected, row in matrix.items():
        cells = ", ".join(f"{k}={v}" for k, v in row.items())
        print(f"  esperado {expected}: {cells}")

    print(f"\n-- Divergências ({len(report['divergencias'])}) --")
    for div in report["divergencias"]:
        print(
            f"  {div['arquivo']} | {div['campo']} | "
            f"esperado={div['esperado']!r} | obtido={div['obtido']!r}"
        )

    if report["erros"]:
        print(f"\n-- Erros de avaliação ({len(report['erros'])}) --")
        for err in report["erros"]:
            print(f"  {err['arquivo']}: {err['erro']}")

    if report.get("_output_path"):
        print(f"\nResultado salvo em: {report['_output_path']}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Avalia a classificação por IA contra o gabarito (XLSX) e os documentos."
    )
    parser.add_argument("--baseline", default=str(DEFAULT_BASELINE), help="Caminho do XLSX")
    parser.add_argument("--eval-dir", default=str(DEFAULT_EVAL_DIR), help="Pasta dos documentos")
    parser.add_argument(
        "--manifest",
        default=None,
        help="CSV arquivo;norma_esperada (padrão: <eval-dir>/manifest.csv)",
    )
    parser.add_argument("--provider", default=None, help="Provedor a testar (ex.: gemini)")
    parser.add_argument("--model", default=None, help="Modelo a testar (ex.: gemini-3.5-flash)")
    parser.add_argument(
        "--output",
        default=None,
        help="JSON de saída (padrão: <eval-dir>/resultado_avaliacao.json)",
    )
    args = parser.parse_args(argv)

    try:
        report = run_evaluation(
            Path(args.baseline),
            Path(args.eval_dir),
            Path(args.manifest) if args.manifest else None,
            provider=args.provider,
            model=args.model,
            output_path=Path(args.output) if args.output else None,
        )
    except (FileNotFoundError, ValueError) as exc:
        print(f"Erro: {exc}", file=sys.stderr)
        return 2

    print_report(report)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
