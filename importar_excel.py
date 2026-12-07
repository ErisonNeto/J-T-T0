from __future__ import annotations

import argparse
import glob
import os
import re
import unicodedata
from pathlib import Path

import pandas as pd
from dotenv import load_dotenv

import requests

load_dotenv(Path(__file__).resolve().parent / ".env")

JT_API_URL = os.getenv("JT_API_URL", "https://jt-api.rockettechbr.com.br").strip().rstrip("/")
JT_API_KEY = os.getenv("JT_API_KEY", "").strip()

META_T0 = 0.70
RM_ALVO = "ORLEAN DA SILVA DO NASCIMENTO"
BATCH_SIZE = 500


def norm_text(v) -> str:
    if pd.isna(v):
        return ""
    s = str(v).strip()
    s = unicodedata.normalize("NFKD", s)
    s = "".join(c for c in s if not unicodedata.combining(c))
    return re.sub(r"\s+", " ", s).upper()


def norm_code(v) -> str:
    if pd.isna(v):
        return ""
    s = str(v).strip()
    return s[:-2] if s.endswith(".0") else s


def pick_col(df: pd.DataFrame, *aliases: str) -> str | None:
    cols = {norm_text(c): c for c in df.columns}
    for alias in aliases:
        col = cols.get(norm_text(alias))
        if col:
            return col
    return None


def classify_t0_sheets(path: str) -> list[tuple[str, str]]:
    """Reconhece TODAS as abas detalhadas do XLSX (o JMS divide acima de 500 mil linhas).

    Evita descartar sheet2, sheet3 etc. Para relatórios consolidados, mantém
    somente a aba preferencial: as outras podem ser visões alternativas.
    """
    try:
        xls = pd.ExcelFile(path, engine="openpyxl")
    except Exception:
        return []

    padrao: list[tuple[str, str]] = []
    consolidado: list[tuple[str, str]] = []
    cols_padrao = {norm_text(c) for c in (
        "Número da Remessa", "Código da base",
        "Horário bipagem de recebimento", "Horário da entrega",
    )}
    cols_consolidado = {norm_text(c) for c in (
        "Código da base", "quantidade a entregar", "entregue",
    )}
    for sheet in xls.sheet_names:
        try:
            sample = pd.read_excel(xls, sheet_name=sheet, nrows=3)
        except Exception:
            continue
        cols = {norm_text(c) for c in sample.columns}
        if cols_padrao.issubset(cols):
            padrao.append(("padrao", sheet))
        elif cols_consolidado.issubset(cols) and (
            norm_text("T日签收率-签收率") in cols
            or norm_text("Horário de término do prazo de coleta") in cols
        ):
            consolidado.append(("consolidado", sheet))
    if padrao:
        return padrao
    if consolidado:
        return sorted(consolidado, key=lambda item: (norm_text(item[1]) != "SHEET0", item[1]))[:1]
    return []


def classify_t0_file(path: str) -> tuple[str, str | None]:
    """API legada preservada para rotinas que esperam apenas a primeira aba."""
    items = classify_t0_sheets(path)
    return items[0] if items else ("ignorar", None)


def find_files() -> tuple[list[tuple[str, str, str]], str]:
    files = [f for f in glob.glob("*.xlsx") if not os.path.basename(f).startswith("~$")]
    gestao_files: list[str] = []
    fontes: list[tuple[str, str, str]] = []

    for path in files:
        nome = norm_text(Path(path).name)
        if "GESTAO DE COLABORADORES" in nome or "RESPONSAVEIS" in nome:
            gestao_files.append(path)
            continue

        for tipo, sheet in classify_t0_sheets(path):
            fontes.append((path, tipo, sheet))

    if not gestao_files:
        raise FileNotFoundError("Nenhum arquivo de Gestão de colaboradores .xlsx encontrado na pasta.")
    if not fontes:
        raise FileNotFoundError(
            "Nenhum relatório T0 reconhecido. Aceitos: relatório padrão/lista e consolidado histórico."
        )

    gestao_files.sort(key=lambda p: os.path.getmtime(p), reverse=True)
    fontes.sort(key=lambda item: item[0].lower())
    return fontes, gestao_files[0]


def read_t0_padrao(path: str, sheet: str) -> pd.DataFrame:
    # Leitura seletiva: o JMS pode dividir um export em múltiplas abas
    # de 500 mil linhas; carregar somente as colunas úteis reduz a memória.
    cols_uteis = {
        norm_text(c) for c in (
            "Número da Remessa", "Nome da base", "Nome da filial", "Base",
            "Código da base", "Horário bipagem de recebimento", "Horário da entrega",
        )
    }
    df = pd.read_excel(
        path, sheet_name=sheet, engine="openpyxl",
        usecols=lambda col: norm_text(col) in cols_uteis,
    )

    c_remessa = pick_col(df, "Número da Remessa")
    # Relatorios Detalhes usam Nome da filial; Gestao fornece o nome oficial.
    c_base = pick_col(df, "Nome da base", "Nome da filial", "Base")
    c_codigo = pick_col(df, "Código da base")
    c_receb = pick_col(df, "Horário bipagem de recebimento")
    c_entrega = pick_col(df, "Horário da entrega")

    missing = [
        nome
        for nome, col in [
            ("Número da Remessa", c_remessa),
            ("Código da base", c_codigo),
            ("Horário bipagem de recebimento", c_receb),
            ("Horário da entrega", c_entrega),
        ]
        if col is None
    ]
    if missing:
        raise ValueError(f"{Path(path).name}/{sheet}: colunas ausentes: {missing}")

    # Rejeita exportacao JMS com apenas cabecalhos ou linhas formatadas vazias.
    remessas_preenchidas = df[c_remessa].notna() & df[c_remessa].astype(str).str.strip().ne("")
    remessas_preenchidas &= ~df[c_remessa].astype(str).str.strip().str.lower().isin(("nan", "none"))
    if not remessas_preenchidas.any():
        raise ValueError(
            f"RELATORIO T0 VAZIO: {Path(path).name}/{sheet} contem apenas "
            "cabecalhos/linhas vazias, sem numero de remessa. "
            "No JMS, selecione D-1 nas datas inicial e final, clique Consultar, "
            "aguarde os resultados e somente entao Exportar; confirme o download completo. "
            "NENHUM registro foi gravado no PostgreSQL."
        )

    out = pd.DataFrame(
        {
            "numero_remessa": df[c_remessa].fillna("").astype(str).str.strip(),
            "base": (df[c_base].fillna("").astype(str).str.strip()
                     if c_base is not None else pd.Series("", index=df.index, dtype="object")),
            "codigo_base": df[c_codigo].map(norm_code),
            "recebimento": excel_date_to_datetime(df[c_receb]),
            "entrega": excel_date_to_datetime(df[c_entrega]),
        }
    )

    out = out[
        out["recebimento"].notna()
        & out["codigo_base"].ne("")
        & out["numero_remessa"].ne("")
        & out["numero_remessa"].str.lower().ne("nan")
    ].copy()

    if out.empty:
        raise ValueError(
            f"RELATORIO T0 SEM REMESSAS VALIDAS: {Path(path).name}/{sheet}. "
            "Existem celulas preenchidas, mas nenhuma remessa possui simultaneamente "
            "numero, codigo da base e horario de recebimento valido. "
            "Confira os filtros e datas da consulta JMS. NENHUM dado foi gravado."
        )

    out["data"] = out["recebimento"].dt.date
    out["t0_ok"] = out["entrega"].notna() & (out["entrega"].dt.date == out["data"])
    return out


def excel_date_to_datetime(series: pd.Series) -> pd.Series:
    """Converte numeros seriais do Excel e timestamps textuais, preservando a hora.

    Valores como 46336.153356 significam 10/11/2026 03:40 (nao 1970).
    Tambem aceita campos vazios e celulas datetime.
    """
    numeric = pd.to_numeric(series, errors="coerce")
    serial = numeric.between(20000, 80000, inclusive="both")
    converted = pd.Series(pd.NaT, index=series.index, dtype="datetime64[ns]")
    if serial.any():
        converted.loc[serial] = pd.to_datetime(
            numeric.loc[serial], unit="D", origin="1899-12-30", errors="coerce"
        )
    if (~serial).any():
        converted.loc[~serial] = pd.to_datetime(
            series.loc[~serial], errors="coerce", dayfirst=True
        )
    return converted


def read_t0_consolidado(path: str, sheet: str) -> pd.DataFrame:
    df = pd.read_excel(path, sheet_name=sheet, engine="openpyxl")

    c_data = pick_col(df, "Horário de término do prazo de coleta", "Data", "Dia", "Data T0")
    c_codigo = pick_col(df, "Código da base")
    c_base = pick_col(df, "Nome da base", "Nome da filial", "Base")
    c_total = pick_col(df, "quantidade a entregar", "Qtd a entregar", "Total")
    c_ok = pick_col(df, "entregue", "Entregue T0", "T0 OK")
    c_taxa = pick_col(df, "T日签收率-签收率", "Taxa T0", "T0")

    missing = [
        nome
        for nome, col in [
            ("Data", c_data),
            ("Código da base", c_codigo),
            ("Nome da base", c_base),
            ("quantidade a entregar", c_total),
            ("entregue", c_ok),
        ]
        if col is None
    ]
    if missing:
        raise ValueError(f"{Path(path).name}/{sheet}: colunas ausentes: {missing}")

    out = pd.DataFrame(
        {
            "data": excel_date_to_datetime(df[c_data]).dt.date,
            "codigo_base": df[c_codigo].map(norm_code),
            "base": df[c_base].fillna("").astype(str).str.strip(),
            "total_pedidos": pd.to_numeric(df[c_total], errors="coerce").fillna(0).astype(int),
            "t0_ok": pd.to_numeric(df[c_ok], errors="coerce").fillna(0).astype(int),
        }
    )

    out = out[
        out["data"].notna()
        & out["codigo_base"].ne("")
        & out["total_pedidos"].gt(0)
    ].copy()

    out["t0_ok"] = out[["t0_ok", "total_pedidos"]].min(axis=1).clip(lower=0).astype(int)
    out["t0_perdido"] = out["total_pedidos"] - out["t0_ok"]
    out["taxa_t0"] = (out["t0_ok"] / out["total_pedidos"]).round(4)

    if c_taxa:
        taxa_arquivo = pd.to_numeric(df.loc[out.index, c_taxa], errors="coerce")
        taxa_arquivo = taxa_arquivo.where(taxa_arquivo.abs() <= 1.5, taxa_arquivo / 100)
        out["taxa_divergente"] = (taxa_arquivo - out["taxa_t0"]).abs().gt(0.005).fillna(False)
    else:
        out["taxa_divergente"] = False

    return out


def read_gestao(path: str) -> pd.DataFrame:
    xls = pd.ExcelFile(path, engine="openpyxl")
    sheet = "Responsáveis atuais" if "Responsáveis atuais" in xls.sheet_names else xls.sheet_names[0]
    df = pd.read_excel(path, sheet_name=sheet, engine="openpyxl")

    required = [
        "Nome da base",
        "Estação No.",
        "Regional",
        "Estado(UF)",
        "Responsável da Região",
        "Coordenador",
        "Supervisor",
    ]
    missing = [c for c in required if c not in df.columns]
    if missing:
        raise ValueError(f"Gestão: colunas ausentes: {missing}")

    status_series = (
        df["Status atual"].fillna("").astype(str).str.strip()
        if "Status atual" in df.columns
        else pd.Series("", index=df.index, dtype="object")
    )

    g = pd.DataFrame(
        {
            "codigo_base": df["Estação No."].map(norm_code),
            "base_gestao": df["Nome da base"].fillna("").astype(str).str.strip(),
            "regional": df["Regional"].fillna("").astype(str).str.strip(),
            "uf": df["Estado(UF)"].fillna("").astype(str).str.strip(),
            "rm": df["Responsável da Região"].fillna("").astype(str).str.strip(),
            "coordenador": df["Coordenador"].fillna("").astype(str).str.strip(),
            "supervisor": df["Supervisor"].fillna("").astype(str).str.strip(),
            "status": status_series,
        }
    )

    g = g[g["codigo_base"].ne("")].copy()
    g["sc"] = g["coordenador"].where(g["coordenador"].ne(""), g["supervisor"])
    g["sc"] = g["sc"].replace("", "—")

    g["ativo_rank"] = g["status"].map(
        lambda x: 0 if ("ATIV" in norm_text(x) or "OPERANDO" in norm_text(x)) else 1
    )
    g = (
        g.sort_values(["codigo_base", "ativo_rank"])
        .drop_duplicates("codigo_base", keep="first")
        .drop(columns=["ativo_rank"])
    )
    return g


def enrich_and_filter(df: pd.DataFrame, gestao: pd.DataFrame) -> tuple[pd.DataFrame, int]:
    base = df.merge(gestao, on="codigo_base", how="left")
    sem_match = int(base["rm"].isna().sum())

    defaults = {
        "rm": "",
        "sc": "—",
        "uf": "",
        "regional": "",
        "base_gestao": "",
    }
    for col, default in defaults.items():
        base[col] = base[col].fillna(default)

    base["base"] = base["base_gestao"].where(
        base["base_gestao"].str.strip().ne(""),
        base["base"],
    )

    regional = base[base["rm"].map(norm_text).eq(norm_text(RM_ALVO))].copy()
    return regional, sem_match


def build() -> tuple[pd.DataFrame, dict]:
    fontes, gestao_file = find_files()
    gestao = read_gestao(gestao_file)

    padrao_frames: list[pd.DataFrame] = []
    consol_frames: list[pd.DataFrame] = []
    tipos: list[dict] = []

    for path, tipo, sheet in fontes:
        tipos.append({"arquivo": path, "tipo": tipo, "aba": sheet})
        if tipo == "padrao":
            padrao_frames.append(read_t0_padrao(path, sheet))
        else:
            consol_frames.append(read_t0_consolidado(path, sheet))

    saidas: list[pd.DataFrame] = []
    sem_match_total = 0
    pedidos_unicos = 0
    pedidos_regional = 0
    divergencias_taxa = 0

    if padrao_frames:
        pedidos = pd.concat(padrao_frames, ignore_index=True)
        pedidos["has_entrega"] = pedidos["entrega"].notna().astype(int)
        pedidos = pedidos.sort_values(
            ["numero_remessa", "has_entrega", "entrega"],
            na_position="first",
        )
        pedidos = (
            pedidos.drop_duplicates("numero_remessa", keep="last")
            .drop(columns=["has_entrega"])
        )
        pedidos_unicos = len(pedidos)

        regional, sem_match = enrich_and_filter(pedidos, gestao)
        sem_match_total += sem_match
        pedidos_regional = len(regional)

        raw = (
            regional.groupby(
                ["data", "codigo_base", "base", "regional", "uf", "rm", "sc"],
                dropna=False,
            )
            .agg(
                total_pedidos=("numero_remessa", "nunique"),
                t0_ok=("t0_ok", "sum"),
            )
            .reset_index()
        )
        raw["total_pedidos"] = raw["total_pedidos"].astype(int)
        raw["t0_ok"] = raw["t0_ok"].astype(int)
        raw["t0_perdido"] = raw["total_pedidos"] - raw["t0_ok"]
        raw["taxa_t0"] = (raw["t0_ok"] / raw["total_pedidos"]).round(4)
        raw["prioridade_fonte"] = 2
        saidas.append(raw)

    if consol_frames:
        consolidado = pd.concat(consol_frames, ignore_index=True)
        divergencias_taxa = int(consolidado["taxa_divergente"].sum())
        consolidado = consolidado.drop_duplicates(
            ["data", "codigo_base"],
            keep="last",
        )
        regional_c, sem_match = enrich_and_filter(consolidado, gestao)
        sem_match_total += sem_match

        con = regional_c[
            [
                "data",
                "codigo_base",
                "base",
                "regional",
                "uf",
                "rm",
                "sc",
                "total_pedidos",
                "t0_ok",
                "t0_perdido",
                "taxa_t0",
            ]
        ].copy()
        con["prioridade_fonte"] = 1
        saidas.append(con)

    if not saidas:
        raise RuntimeError("Nenhuma linha T0 válida foi gerada.")

    final = pd.concat(saidas, ignore_index=True)
    antes = len(final)

    final = final.sort_values(["data", "codigo_base", "prioridade_fonte"])
    final = final.drop_duplicates(["data", "codigo_base"], keep="last")
    sobreposicoes = antes - len(final)

    final = (
        final.drop(columns=["prioridade_fonte"])
        .sort_values(["data", "base"])
        .reset_index(drop=True)
    )

    return final, {
        "fontes": tipos,
        "gestao": gestao_file,
        "pedidos_unicos": pedidos_unicos,
        "pedidos_regional": pedidos_regional,
        "sem_match_gestao": sem_match_total,
        "sobreposicoes": sobreposicoes,
        "divergencias_taxa": divergencias_taxa,
        "linhas_agregadas": len(final),
        "data_min": final["data"].min() if len(final) else None,
        "data_max": final["data"].max() if len(final) else None,
    }


def to_api_records(df: pd.DataFrame) -> list[dict]:
    cols = [
        "data",
        "codigo_base",
        "base",
        "regional",
        "uf",
        "rm",
        "sc",
        "total_pedidos",
        "t0_ok",
        "t0_perdido",
        "taxa_t0",
    ]

    records: list[dict] = []
    for row in df[cols].to_dict(orient="records"):
        clean: dict = {}
        for key, value in row.items():
            if pd.isna(value):
                clean[key] = None
            elif key == "data":
                clean[key] = pd.Timestamp(value).date().isoformat()
            elif hasattr(value, "item"):
                clean[key] = value.item()
            else:
                clean[key] = value
        records.append(clean)
    return records


def upload(df: pd.DataFrame) -> None:
    if df.empty:
        raise RuntimeError("IMPORTACAO CANCELADA: zero registros validos; nenhuma gravacao realizada.")
    records = to_api_records(df)
    if not records:
        raise RuntimeError("IMPORTACAO CANCELADA: zero registros validos; nenhuma gravacao realizada.")
    if not JT_API_KEY:
        raise RuntimeError("JT_API_KEY ausente no arquivo .env")

    url = f"{JT_API_URL.rstrip('/')}/import"
    headers = {"X-API-Key": JT_API_KEY, "Content-Type": "application/json"}
    session = requests.Session()
    total = len(records)

    for start in range(0, total, BATCH_SIZE):
        batch = records[start:start + BATCH_SIZE]
        payload = {
            "tabela": "t0_diario",
            "chave": ["data", "codigo_base"],
            "registros": batch,
            "criar_tabela": False,
            "adicionar_colunas": False,
        }
        try:
            response = session.post(url, json=payload, headers=headers, timeout=(15, 120))
            response.raise_for_status()
        except requests.RequestException as exc:
            detail = ""
            if getattr(exc, "response", None) is not None:
                detail = f" HTTP {exc.response.status_code}: {exc.response.text[:1000]}"
            raise RuntimeError(
                f"Falha ao importar T0 pela JT API no lote {start+1}-{min(start+BATCH_SIZE,total)}.{detail}"
            ) from exc
        print(f"  JT API: {min(start+len(batch),total):,}/{total:,} linhas enviadas")


def main() -> None:
    parser = argparse.ArgumentParser(
        description=(
            "Importa automaticamente T0 padrão/lista + consolidado histórico "
            "+ Gestão de colaboradores para a JT API."
        )
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Processa e mostra o resumo sem gravar na JT API.",
    )
    args = parser.parse_args()

    df, info = build()
    if df.empty:
        raise RuntimeError(
            "IMPORTACAO CANCELADA: nenhum registro da regional Orlean foi gerado. "
            "Verifique os dados do relatorio e o cruzamento com Gestao de colaboradores. "
            "Nenhum registro foi enviado ao PostgreSQL."
        )

    print("=" * 72)
    print("IMPORTAÇÃO T0 - J&T")
    print("=" * 72)
    print("Fontes T0 reconhecidas:")
    for item in info["fontes"]:
        print(
            f"  - [{item['tipo'].upper()}] "
            f"{item['arquivo']} | aba: {item['aba']}"
        )

    print(f"Gestão: {info['gestao']}")
    if info["pedidos_unicos"]:
        print(
            "Pedidos únicos no(s) arquivo(s) padrão: "
            f"{info['pedidos_unicos']:,}"
        )
        print(
            f"Pedidos padrão da regional {RM_ALVO}: "
            f"{info['pedidos_regional']:,}"
        )

    print(
        "Pedidos/linhas sem match na Gestão: "
        f"{info['sem_match_gestao']:,}"
    )
    print(
        "Sobreposições data+base removidas: "
        f"{info['sobreposicoes']:,}"
    )

    if info["divergencias_taxa"]:
        print(
            "ATENÇÃO: "
            f"{info['divergencias_taxa']:,} linhas consolidadas têm taxa "
            "pronta divergente de entregue/total (>0,5 p.p.)."
        )

    print(f"Período final: {info['data_min']} a {info['data_max']}")
    print(
        "Linhas diárias/base geradas: "
        f"{info['linhas_agregadas']:,}"
    )

    total = int(df["total_pedidos"].sum())
    ok = int(df["t0_ok"].sum())
    taxa = ok / total if total else 0
    print(
        f"T0 consolidado do período importado: {taxa:.2%} "
        f"| Meta: {META_T0:.0%}"
    )

    if args.dry_run:
        print("DRY-RUN: nada gravado na JT API.")
        return

    upload(df)
    print("Importação concluída com sucesso na JT API.")


if __name__ == "__main__":
    main()
