import json
from datetime import date
from decimal import Decimal

from syncronizer.core.extract import ExtractContext
from syncronizer.endpoints.fornecimentos import FornecimentosEndpoint


def _row(**over):
    base = {
        "COD_FORNECIMENTO": 41021, "DATA": date(2026, 8, 5),
        "COD_LOTE": 10132, "COD_CURRAL": 252, "COD_RACAO_PROD": 10023, "TRATO": 4,
        "PREVISTO_KG": Decimal("250.0500"), "REALIZADO_KG": Decimal("280.0000"),
        "SOBRA_KG": Decimal("0.0000"), "QTD_CABECAS": 108,
        "MS_PCT": Decimal("55.5000"), "CUSTO_KG_MN": Decimal("0.6000"),
    }
    base.update(over)
    return base


def test_transform_shape_and_types():
    ep = FornecimentosEndpoint()
    r = ep.transform(_row())
    assert r["COD_FORNECIMENTO"] == "41021" and ep.make_pk(r) == "41021"
    assert r["DATA"] == "2026-08-05"
    assert r["COD_LOTE"] == "10132" and r["COD_CURRAL"] == "252"
    assert r["TRATO"] == 4 and isinstance(r["TRATO"], int)
    assert r["PREVISTO_KG"] == 250.05 and isinstance(r["PREVISTO_KG"], float)
    assert r["REALIZADO_KG"] == 280.0
    assert r["QTD_CABECAS"] == 108 and isinstance(r["QTD_CABECAS"], int)
    assert r["MS_PCT"] == 55.5
    assert r["CUSTO_KG_MN"] == 0.6


def test_kg_zero_e_dado_real_mas_custo_zero_vira_none():
    """kg 0 é trato previsto e não fornecido (há linhas assim na base real) e VIAJA
    como 0.0; custo 0,0000 é o default "não informado" do TGC e vira None —
    encaminhá-lo plantaria custo alimentar falso de R$ 0/kg."""
    ep = FornecimentosEndpoint()
    r = ep.transform(_row(REALIZADO_KG=Decimal("0.0000"), SOBRA_KG=Decimal("0.0000"),
                          CUSTO_KG_MN=Decimal("0.0000")))
    assert r["REALIZADO_KG"] == 0.0 and r["SOBRA_KG"] == 0.0     # dado real
    assert r["CUSTO_KG_MN"] is None                              # não informado
    assert ep.transform(_row(CUSTO_KG_MN=None))["CUSTO_KG_MN"] is None
    # custo preenchido viaja como float
    assert ep.transform(_row(CUSTO_KG_MN=Decimal("0.6000")))["CUSTO_KG_MN"] == 0.6


def test_data_e_do_fornecimento_nunca_a_de_registro():
    """CFORN_DATAFORNECIDO é a data do trato; CFORN_DATAREG é quando foi digitado
    (há linhas que divergem na base real — registro na manhã seguinte). Usar a data de
    registro jogaria o consumo no dia errado. Não existe coluna CFORN_DATA."""
    spec = FornecimentosEndpoint().extract_spec(ExtractContext(last_watermark=None))
    assert "CFORN_DATAFORNECIDO" in spec.sql
    assert "CFORN_DATAREG" not in spec.sql


def test_extract_spec_filtra_d1_full_scan():
    """O dia corrente fica de fora (vários tratos lançados ao longo do dia + sobra que
    só fecha no dia seguinte): espelhar o dia aberto enviaria consumo parcial."""
    ep = FornecimentosEndpoint()
    spec = ep.extract_spec(ExtractContext(last_watermark=None))
    assert "CAD_FORNECIMENTO" in spec.sql and spec.params == ()
    assert "CFORN_DATAFORNECIDO < CURRENT_DATE" in spec.sql
    assert spec.incremental is False and ep.incremental_column is None
    assert "LIMIT" not in spec.sql.upper()      # Firebird usa FIRST/SKIP


def test_curral_zero_sentinela_vira_none():
    r = FornecimentosEndpoint().transform(_row(COD_CURRAL=0))
    assert r["COD_CURRAL"] is None


def test_cod_racao_prod_e_a_dieta_fornecida_nao_a_prevista():
    """CFORN_CODRACAOPROD dá o corte por dieta no relatório de Tratos (join com
    racoes_tgc.cod_racao_prod). NÃO confundir com CFORN_CODRACAOPROD_PREV (a dieta
    PREVISTA pelo plano) nem com CFORN_CODRACAOPROD_FORN, que existem na mesma tabela:
    o relatório quer a dieta efetivamente fornecida."""
    ep = FornecimentosEndpoint()
    assert ep.transform(_row())["COD_RACAO_PROD"] == "10023"
    # sentinela 0 do TGC não vira referência pendurada no destino
    assert ep.transform(_row(COD_RACAO_PROD=0))["COD_RACAO_PROD"] is None
    spec = ep.extract_spec(ExtractContext(last_watermark=None))
    assert "CFORN_CODRACAOPROD " in spec.sql        # a coluna, com o espaço do alias
    assert "CFORN_CODRACAOPROD_PREV" not in spec.sql
    assert "CFORN_CODRACAOPROD_FORN" not in spec.sql


class _Resp:
    content = b"{}"

    def __init__(self, data):
        self._data = data

    def json(self):
        return self._data


class _Http:
    def __init__(self, data):
        self.data = data
        self.calls = []

    def request(self, method, path, json=None):
        self.calls.append((method, path, json))
        return _Resp(self.data)


def _unsent(cod):
    r = FornecimentosEndpoint().transform(_row(COD_FORNECIMENTO=cod))
    return {"pk": str(cod), "payload": json.dumps(r), "deleted": False}


def test_send_posts_batch_under_fornecimentos_key_without_farm_id():
    ep = FornecimentosEndpoint()
    http = _Http({"inserted": 2, "updated": 0, "errors": []})
    res = ep.send(http, [_unsent(41020), _unsent(41021)])
    assert set(res.ok) == {"41020", "41021"} and res.failed == []
    method, path, body = http.calls[0]
    assert method == "POST" and path == "/api/integracoes/tgc/fornecimentos"
    assert len(body["fornecimentos"]) == 2
    assert "farm_id" not in body
    assert all("farm_id" not in item for item in body["fornecimentos"])


def test_send_reconciles_per_item_errors():
    ep = FornecimentosEndpoint()
    http = _Http({"inserted": 1, "errors": [
        {"index": 1, "chave": "41021", "message": "lote inexistente"}]})
    res = ep.send(http, [_unsent(41020), _unsent(41021)])
    assert res.ok == ["41020"] and [pk for pk, _ in res.failed] == ["41021"]


def test_sem_corte_inclui_horarios_e_reconhece_formato_anterior(monkeypatch):
    from syncronizer.core.hashing import row_hash

    monkeypatch.delenv("TGC_HORARIOS_DESDE", raising=False)
    ep = FornecimentosEndpoint()
    assert ep.inspect_table == "CAD_FORNECIMENTO"
    ctx = ExtractContext(available_columns=frozenset({"CFORN_HORA", "CFORN_DATAREG"}))
    assert "CFORN_HORA AS HORA_TGC" in ep.extract_spec(ctx).sql
    original = ep.transform(_row())
    current = ep.transform(_row(HORA_TGC="07:11:00", DATA_REGISTRO=date(2026, 8, 6)))
    assert current["HORA_TGC"] == "07:11:00" and current["DATA_REGISTRO"] == "2026-08-06"
    assert ep.legacy_hash(current) == row_hash(original)
    assert ep.legacy_hash(original) is None


def test_horarios_opcionais_por_versao_e_data_de_fornecimento(monkeypatch):
    from datetime import datetime, time
    from syncronizer.core.hashing import row_hash

    monkeypatch.setenv("TGC_HORARIOS_DESDE", "2026-08-01")
    ep = FornecimentosEndpoint()
    ctx = ExtractContext(available_columns=frozenset({"CFORN_HORA", "CFORN_DATAREG"}))
    sql = ep.extract_spec(ctx).sql
    assert "CFORN_HORA AS HORA_TGC" in sql and "CFORN_HORA_INI" not in sql
    assert "CFORN_DATAREG AS DATA_REGISTRO" in sql
    assert "CFORN_DATAFORNECIDO < CURRENT_DATE" in sql
    assert "HORA_TGC" not in ep.transform(_row())
    row = _row(HORA_TGC=time(0, 0), HORA_INICIO=None, HORA_FIM=time(9, 11, 1),
               DATA_REGISTRO=date(2026, 8, 6), CONTABILIZADO_EM=datetime(2026, 8, 6, 9, 21),
               ALTERADO_EM="2026-08-07 11:12:23.1234")
    record = ep.transform(row)
    assert record["DATA"] == "2026-08-05" and record["DATA_REGISTRO"] == "2026-08-06"
    assert record["HORA_TGC"] == "00:00:00" and record["HORA_INICIO"] is None
    assert record["HORA_FIM"] == "09:11:01"
    assert record["CONTABILIZADO_EM"] == "2026-08-06T09:21:00"
    assert record["ALTERADO_EM"] == "2026-08-07T11:12:23.1234"
    assert row_hash(record) == row_hash(ep.transform(row))
    assert row_hash(record) != row_hash(ep.transform(dict(row, HORA_TGC=time(9, 5))))


def test_corte_dos_horarios_nao_corta_kg(monkeypatch):
    monkeypatch.setenv("TGC_HORARIOS_DESDE", "2026-08-06")
    ep = FornecimentosEndpoint()
    old = ep.transform(_row(HORA_TGC="07:11:00"))
    assert old == ep.transform(_row()) and old["REALIZADO_KG"] == 280.0
    assert ep.transform(_row(DATA=date(2026, 8, 6), HORA_TGC="07:12:00"))["HORA_TGC"] == "07:12:00"


def test_data_invalida_nao_interrompe_inicializacao(monkeypatch):
    import pytest

    monkeypatch.setenv("TGC_HORARIOS_DESDE", "01/02/2026")
    ep = FornecimentosEndpoint()
    with pytest.raises(ValueError, match="TGC_HORARIOS_DESDE"):
        ep.extract_spec(ExtractContext())


def test_orquestrador_descobre_colunas_e_reenvia_correcao(tmp_path, monkeypatch):
    import logging
    from datetime import time
    from syncronizer.core.orchestrator import run_cycle
    from syncronizer.db.store import ControlStore

    class FakeFirebird:
        def __init__(self, hour):
            self.hour = hour

        def connect(self):
            return self

        def close(self):
            pass

        def fetch(self, sql, params=()):
            if "RDB$RELATION_FIELDS" in sql:
                assert params == ("CAD_FORNECIMENTO",)
                if self.hour:
                    yield {"FIELD_NAME": "CFORN_HORA          "}
                return
            assert ("CFORN_HORA AS HORA_TGC" in sql) == bool(self.hour)
            assert "CFORN_HORA_INI" not in sql
            yield _row(HORA_TGC=self.hour) if self.hour else _row()

    monkeypatch.delenv("TGC_HORARIOS_DESDE", raising=False)
    ep = FornecimentosEndpoint()
    store = ControlStore(tmp_path / "controle.db")
    http = _Http({"inserted": 1, "errors": []})

    def cycle(hour):
        return run_cycle([ep], FakeFirebird(hour), store, http, logging.getLogger("test"), 100)

    try:
        assert cycle(None).endpoint(ep.name).sent == 1
        assert "HORA_TGC" not in http.calls[0][2]["fornecimentos"][0]
        # Mesmo com as colunas disponíveis, a atualização não força o histórico.
        ep = FornecimentosEndpoint()
        assert cycle(time(7, 11)).endpoint(ep.name).sent == 0
        monkeypatch.setenv("TGC_HORARIOS_DESDE", "2026-08-05")
        ep = FornecimentosEndpoint()
        assert cycle(None).endpoint(ep.name).sent == 0
        assert cycle(time(7, 11)).endpoint(ep.name).sent == 1
        assert cycle(time(7, 11)).endpoint(ep.name).sent == 0
        assert cycle(time(8, 17)).endpoint(ep.name).sent == 1
        assert http.calls[-1][2]["fornecimentos"][0]["HORA_TGC"] == "08:17:00"
    finally:
        store.close()


def test_padrao_preserva_enviados_e_inclui_novos_pendentes_e_correcoes(tmp_path, monkeypatch):
    import logging
    from syncronizer.core.hashing import canonical_json, row_hash
    from syncronizer.core.orchestrator import run_cycle
    from syncronizer.db.store import ControlStore

    monkeypatch.delenv("TGC_HORARIOS_DESDE", raising=False)
    ep = FornecimentosEndpoint()
    path = tmp_path / "controle.db"
    store = ControlStore(path)
    try:
        store.ensure_endpoint_table(ep.name)
        for pk in (1, 2, 3):
            old = ep.transform(_row(COD_FORNECIMENTO=pk))
            store.upsert_many(ep.name, [(str(pk), canonical_json(old), row_hash(old))])
        store.mark_sent(ep.name, ["1", "2"])
    finally:
        store.close()

    rows = [
        _row(COD_FORNECIMENTO=1, HORA_TGC="06:00:00"),
        _row(COD_FORNECIMENTO=2, HORA_TGC="07:00:00", REALIZADO_KG=Decimal("281")),
        _row(COD_FORNECIMENTO=3, HORA_TGC="08:00:00"),
        _row(COD_FORNECIMENTO=4, HORA_TGC="09:00:00"),
    ]

    class Firebird:
        def connect(self):
            return self

        def fetch(self, sql, params):
            if "RDB$RELATION_FIELDS" in sql:
                return [{"FIELD_NAME": "CFORN_HORA"}]
            assert "CFORN_HORA AS HORA_TGC" in sql
            return rows

    http = _Http({"inserted": 3, "errors": []})

    def cycle():
        # Reabre o controle como num reinício do serviço.
        store = ControlStore(path)
        try:
            stats = run_cycle([FornecimentosEndpoint()], Firebird(), store, http,
                              logging.getLogger("test"), 100).endpoint(ep.name)
            assert not stats.errors
            return stats
        finally:
            store.close()

    stats = cycle()
    assert (stats.sent, stats.unchanged, stats.changed, stats.inserted) == (3, 1, 2, 1)
    sent = http.calls[-1][2]["fornecimentos"]
    assert [(r["COD_FORNECIMENTO"], r["HORA_TGC"]) for r in sent] == [
        ("2", "07:00:00"), ("3", "08:00:00"), ("4", "09:00:00"),
    ]
    assert sent[0]["REALIZADO_KG"] == 281.0
    assert cycle().sent == 0 and len(http.calls) == 1
    rows[3]["HORA_TGC"] = "09:15:00"
    assert cycle().sent == 1
    assert http.calls[-1][2]["fornecimentos"][0]["HORA_TGC"] == "09:15:00"
    assert cycle().sent == 0
    monkeypatch.setenv("TGC_HORARIOS_DESDE", "2026-08-05")
    assert cycle().sent == 1
    assert http.calls[-1][2]["fornecimentos"][0]["COD_FORNECIMENTO"] == "1"
    monkeypatch.delenv("TGC_HORARIOS_DESDE")
    assert cycle().sent == 0
