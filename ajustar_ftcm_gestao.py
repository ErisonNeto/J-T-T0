"""Ajuste pontual, auditável e idempotente de F TCM-PA na Gestão PostgreSQL.

A fonte de verdade é public.jt_gestao_bases. Não altera T0/SLA/outros históricos.
Uso:
    python ajustar_ftcm_gestao.py            # leitura/auditoria (padrão)
    python ajustar_ftcm_gestao.py --aplicar   # atualiza apenas código 961621
"""
from __future__ import annotations

import argparse
import os
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

load_dotenv(Path(__file__).resolve().parent / ".env")
API = os.getenv("JT_API_URL", "https://jt-api.rockettechbr.com.br").rstrip("/")
KEY = os.getenv("JT_API_KEY", "").strip()
CODIGO = "961621"
NOME = "F TCM-PA"
RESPONSAVEL = "FERNANDO SILVA OLIVEIRA"
CAMPOS = ("base_codigo", "base_nome", "uf", "rm", "sc", "regional",
          "coordenador", "supervisor", "atualizado_em")


def consulta(session: requests.Session) -> list[dict]:
    r = session.post(
        API + "/query",
        headers={"X-API-Key": KEY},
        json={"sql": ("SELECT " + ", ".join(CAMPOS) +
                       " FROM public.jt_gestao_bases WHERE base_codigo = %s"),
              "params": [CODIGO]},
        timeout=(15, 90),
    )
    r.raise_for_status()
    result = r.json()
    colunas = result.get("colunas") or []
    rows = result.get("rows") or []
    return [dict(zip(colunas, row)) for row in rows]


def main() -> None:
    p = argparse.ArgumentParser()
    p.add_argument("--aplicar", action="store_true")
    args = p.parse_args()
    if not KEY:
        raise RuntimeError("JT_API_KEY ausente no .env (não compartilhe a chave).")
    with requests.Session() as s:
        rows = consulta(s)
        if len(rows) != 1:
            raise RuntimeError(f"Esperava 1 cadastro para base {CODIGO}; encontrado: {len(rows)}")
        row = rows[0]
        name = str(row.get("base_nome") or "").upper().strip()
        rm = str(row.get("rm") or "").upper().strip()
        if name != NOME or "ORLEAN" not in rm:
            raise RuntimeError(f"Base/Regional inesperados: {name} / {rm}. Nenhum dado alterado.")
        print(f"CADASTRO ATUAL: {CODIGO} {name} | R/M={rm}")
        print(f"  Supervisor={row.get('supervisor')} | S/C={row.get('sc')}")
        if (str(row.get("sc") or "").upper().strip() == RESPONSAVEL
                and str(row.get("supervisor") or "").upper().strip() == RESPONSAVEL):
            print("A Gestão do PostgreSQL já está correta. Nenhuma alteração necessária.")
            return
        if not args.aplicar:
            print(f"SIMULAÇÃO: responsável previsto: {RESPONSAVEL}. Nenhum registro modificado.")
            return
        atualizado = {c: row.get(c) for c in CAMPOS}
        atualizado["sc"] = RESPONSAVEL
        atualizado["supervisor"] = RESPONSAVEL
        atualizado["atualizado_em"] = datetime.now(timezone.utc).isoformat(timespec="seconds")
        r = s.post(
            API + "/import",
            headers={"X-API-Key": KEY},
            json={"tabela": "jt_gestao_bases", "chave": ["base_codigo"],
                  "registros": [atualizado], "criar_tabela": False,
                  "adicionar_colunas": False},
            timeout=(15, 120),
        )
        r.raise_for_status()
        conferido = consulta(s)
        if len(conferido) != 1 or conferido[0]["sc"] != RESPONSAVEL or conferido[0]["supervisor"] != RESPONSAVEL:
            raise RuntimeError("Envio efetuado, mas conferência final divergiu! Verifique JT API.")
        print(f"OK: {NOME} ({CODIGO}) atribuído a {RESPONSAVEL} na Gestão PostgreSQL.")
        print("Outras bases e tabelas de resultados não foram alteradas.")


if __name__ == "__main__":
    main()
