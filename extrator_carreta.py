#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
Extrator do Painel de Monitoramento - Carreta Digital (Looker Studio, RBCIP)

Gera `carreta-digital-bi.json` com SÓ DADOS AGREGADOS (totais por estado, região, curso, escola, sexo, raça, PCD, série, idade e recorte).
NÃO consulta nem grava nenhum campo pessoal (nome, CPF, telefone, e-mail, data de nascimento, link do certificado).

Regras de data (definidas pela área):
  - ref           = data da última modificação do relatório no Looker (shareable.modifiedDate), em horário de Brasília.
                    É a "Data de referência" dos cards da página.
  - atualizado_em = data da extração em que os DADOS mudaram pela última vez (comparando o hash de "dados").
                    Se nada mudou, mantém o valor anterior. É o "Atualizado em" das seções da página.
  - extraido_em   = momento da última execução (informativo; não aparece nos cards).

Modos:
  python extrator_carreta.py --har painel.har        # teste offline: lê um HAR salvo do painel (não acessa a internet)
  python extrator_carreta.py --live                  # produção (GitHub Actions): abre o painel com Playwright e repete as consultas
Opções: --saida carreta-digital-bi.json
Falha de forma visível (código 1) e NÃO sobrescreve o arquivo anterior se algo não bater.
"""
import argparse, datetime, hashlib, json, os, sys, time

REPORT_ID = "f5b94cad-8a10-4c0b-8b5b-cde3c97f0526"
PAGE_ID = "82672593"
DATASOURCE = "4fab9a82-e380-4c03-acf1-c43a28a8609f"
EMBED = "https://datastudio.google.com/embed/u/0/reporting/%s/page/542kF" % REPORT_ID
BRT = datetime.timezone(datetime.timedelta(hours=-3))

# campos do schema da fonte (getSchema). Só dimensões NÃO pessoais.
F = {"estado": "_2054630758_", "municipio": "_n1256216375_", "escola": "_2054137999_", "nome": "_2402073_",
     "curso": "_64489596_", "idade": "_69507463_", "raca": "_1733308841_", "sexo": "_2541769_",
     "serie": "_n199687340_", "pcd": "_n1685595563_", "regiao": "_n1881462527_", "recorte": "_n370939960_",
     "periodo": "_n1333726309_"}
CONTA, CONTA_DISTINTO = 2, 3            # aggregation: 2 = contagem, 3 = contagem distinta
NOME = F["nome"]                         # métrica: só conta linhas / valores distintos (nenhum nome é retornado)
IGNORAR = {None, "", "Incompleto", "null"}        # categorias que o próprio painel exclui dos gráficos
CORRECOES_MUNICIPIO = {"Itapõa": "Itapoã"}          # erro de grafia na base do BI (só exibição)
SEXO_PADRAO = {"Masculino", "Feminino", "Prefiro não responder", "Não informado"}  # o resto vira "Outros"


# ----------------------------------------------------------------------------------------------------------------------
# leitura das respostas do Looker (batchedDataV2)
# ----------------------------------------------------------------------------------------------------------------------
def json_looker(texto):
    """As respostas começam com o prefixo anti-XSSI )]}'  ."""
    return json.loads(texto[texto.index("{"):])


def tabela(ds):
    """tableDataset -> lista de linhas (as colunas vêm sem os nulos; nullIndex diz onde eles estavam)."""
    cols = []
    for c in ds["column"]:
        vals = []
        for k in ("stringColumn", "longColumn", "doubleColumn", "booleanColumn"):
            if k in c:
                vals = c[k]["values"]
                break
        nulos = set(c.get("nullIndex", []))
        cols.append((vals, nulos))
    total = max([len(v) + len(n) for v, n in cols] + [0])
    iters = [iter(v) for v, _ in cols]
    return [[None if i in n else next(it, None) for it, (_, n) in zip(iters, cols)] for i in range(total)]


def num(v):
    return int(float(v)) if v not in (None, "") else 0


# ----------------------------------------------------------------------------------------------------------------------
# transporte 1: HAR salvo (teste offline)
# ----------------------------------------------------------------------------------------------------------------------
def meta_do_relatorio(rep):
    """Meta que o painel mostra no medidor de 'Alunos Formados' (gauge-viz > target)."""
    for pg in rep["reportConfig"].get("page", []):
        for c in pg["page"].get("componentConfig", []):
            if c.get("type") == "gauge-viz":
                try:
                    return int(c["propertyConfig"]["componentProperty"]["gaugeVizProperty"]["target"])
                except (KeyError, ValueError, TypeError):
                    pass
    return None


class FonteHar:
    def __init__(self, caminho):
        har = json.load(open(caminho, encoding="utf-8"))
        self.entradas = har["log"]["entries"]
        self.indice = {}
        self.ref_ms = None
        self.t0 = None
        for e in self.entradas:
            u = e["request"]["url"]
            if "getReport" in u and self.ref_ms is None:
                r = json_looker(e["response"]["content"]["text"])
                self.ref_ms = int(r["reportConfig"]["shareable"]["modifiedDate"])
                self.meta = meta_do_relatorio(r)
                self.t0 = e["startedDateTime"]
            if "batchedDataV2" not in u:
                continue
            req = json.loads(e["request"]["postData"]["text"])["dataRequest"]
            resp = json_looker(e["response"]["content"]["text"])["dataResponse"]
            for dr, rp in zip(req, resp):
                ds = rp["dataSubset"][0].get("dataset")
                if not ds or "tableDataset" not in ds:
                    continue
                q = tuple((x["dataTransformation"]["sourceFieldName"], x["dataTransformation"].get("aggregation"))
                          for x in dr["datasetSpec"]["queryFields"])
                nf = len(dr["datasetSpec"].get("filters", []))
                linhas = tabela(ds["tableDataset"])
                atual = self.indice.get(q)
                # prefere a resposta sem filtro e a mais completa
                if atual is None or (nf, -len(linhas)) < (atual[0], -len(atual[1])):
                    self.indice[q] = (nf, linhas)

    def ref(self):
        return self.ref_ms, self.t0

    def consulta(self, dims, metrica, agg):
        # a coluna de dimensão sem agregação aparece como (campo, None) ou (campo, 0) conforme o componente
        for chave in [tuple((d, None) for d in dims) + ((metrica, agg),), tuple((d, 0) for d in dims) + ((metrica, agg),)]:
            if chave in self.indice:
                return self.indice[chave][1]
        raise KeyError("consulta não encontrada no HAR: %s" % (chave,))


# ----------------------------------------------------------------------------------------------------------------------
# transporte 2: ao vivo (Playwright abre o painel público, pega o token da sessão e repete as consultas)
# ----------------------------------------------------------------------------------------------------------------------
def campo(i, fonte, agg=None, metrica=False):
    q = {"name": "qt_x%02d" % i, "datasetNs": "d0", "tableNs": "t0", "dataTransformation": {"sourceFieldName": fonte}}
    if agg is not None:
        q["dataTransformation"]["aggregation"] = agg
    if metrica:
        q["resultTransformation"] = {"analyticalFunction": 0, "isRelativeToBase": False, "bypassCanvasFilters": False}
    return q


def corpo(dims, metrica, agg, linhas=50000):
    kpi = not dims
    qf = [campo(i, d) for i, d in enumerate(dims)] + [campo(len(dims), metrica, agg, True)]
    ctx = {"reportId": REPORT_ID, "pageId": PAGE_ID, "mode": 1,
           "componentId": "cd-rjGUf81ACt4" if kpi else "cd-h5p5eafu5d",
           "displayType": "kpi-metric" if kpi else "simple-table"}
    spec = {"dataset": [{"datasourceId": DATASOURCE, "revisionNumber": 0, "parameterOverrides": []}],
            "queryFields": qf,
            "sortData": [] if kpi else [{"sortColumn": qf[-1], "sortDir": 1}],
            "includeRowsCount": True,
            "relatedDimensionMask": {"addDisplay": False, "addUniqueId": False, "addLatLong": False},
            "dsFilterOverrides": [], "filters": [], "features": [], "dateRanges": [], "contextNsCount": 1,
            "dateRangeDimensions": [{"name": "qt_dr", "datasetNs": "d0", "tableNs": "t0",
                                     "dataTransformation": {"sourceFieldName": F["periodo"]}}],
            "calculatedField": [], "needGeocoding": False, "geoFieldMask": [], "multipleGeocodeFields": [],
            "timezone": "America/Sao_Paulo"}
    if not kpi:
        spec["paginateInfo"] = {"startRow": 1, "rowsCount": linhas}
    return {"dataRequest": [{"requestContext": {"reportContext": ctx, "requestMode": 0}, "datasetSpec": spec,
                             "role": "main", "retryHints": {"useClientControlledRetry": True, "isLastRetry": False,
                                                            "retryCount": 0, "originalRequestId": "%s_0_0" % ctx["componentId"]}}]}


UA = ("Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/130.0.0.0 Safari/537.36")


class FonteViva:
    """Abre o painel público num Chromium, captura o token da sessão (x-rap-xsrf-token) e a configuração do relatório,
    e depois repete as consultas de dados por HTTP. NÃO espera a rede ficar ociosa (o Looker nunca fica)."""

    def __init__(self, tentativas=3):
        from playwright.sync_api import sync_playwright
        self._pw = sync_playwright().start()
        self._br = None
        ultimo = None
        for n in range(1, tentativas + 1):
            try:
                self._conectar()
                return
            except Exception as e:  # noqa
                ultimo = e
                print("Tentativa %d/%d falhou: %s" % (n, tentativas, e), file=sys.stderr)
                self._diagnostico()
                self._fechar_navegador()
        self.fechar()
        raise RuntimeError("não consegui abrir o painel do Looker: %s" % ultimo)

    def _conectar(self):
        embed = os.environ.get("CARRETA_EMBED", EMBED)
        exe = os.environ.get("CHROME_PATH")
        args = {"executable_path": exe} if exe else {}
        self._br = self._pw.chromium.launch(**args)
        self.ctx = self._br.new_context(locale="pt-BR", timezone_id="America/Sao_Paulo", user_agent=UA,
                                        viewport={"width": 1440, "height": 900})
        pg = self.pg = self.ctx.new_page()
        self.token = self.url = self.resp_report = None
        self.rede = []                                   # só URL e status (sem conteúdo) para diagnóstico

        def ao_requisitar(r):
            if "batchedDataV2" in r.url and self.token is None:
                t = r.headers.get("x-rap-xsrf-token")
                if t:
                    self.token, self.url = t, r.url

        def ao_responder(r):
            if "getReport" in r.url and self.resp_report is None and r.ok:
                self.resp_report = r
            if len(self.rede) < 60 and any(h in r.url for h in ("datastudio.google.com", "accounts.google.com", "consent")):
                self.rede.append("%s %s" % (r.status, r.url[:110]))

        pg.on("request", ao_requisitar)
        pg.on("response", ao_responder)
        pg.goto(embed, wait_until="domcontentloaded", timeout=60000)
        fim = time.time() + 90
        while time.time() < fim and not (self.token and self.resp_report):
            pg.wait_for_timeout(500)
        if not self.token:
            raise RuntimeError("token de sessão não apareceu em 90 s (painel pode ter pedido login/consentimento ou mudado)")
        if not self.resp_report:
            raise RuntimeError("getReport não respondeu em 90 s")
        rj = json_looker(self.resp_report.text())
        self.ref_ms = int(rj["reportConfig"]["shareable"]["modifiedDate"])
        self.meta = meta_do_relatorio(rj)

    def _diagnostico(self):
        """Imprime o estado da página SEM salvar captura de tela nem HTML (o painel pode exibir nomes de alunos)."""
        try:
            print("  url final : %s" % self.pg.url, file=sys.stderr)
            print("  título    : %s" % self.pg.title(), file=sys.stderr)
            print("  token     : %s | getReport: %s" % ("sim" if self.token else "não", "sim" if self.resp_report else "não"), file=sys.stderr)
            for linha in self.rede[:30]:
                print("  rede      : %s" % linha, file=sys.stderr)
        except Exception as e:  # noqa
            print("  (sem diagnóstico: %s)" % e, file=sys.stderr)

    def ref(self):
        return self.ref_ms, datetime.datetime.now(datetime.timezone.utc).isoformat()

    def consulta(self, dims, metrica, agg):
        h = {"content-type": "application/json", "x-rap-xsrf-token": self.token,
             "origin": "https://datastudio.google.com", "referer": EMBED, "accept": "application/json, text/plain, */*"}
        r = self.ctx.request.post(self.url, headers=h, data=json.dumps(corpo(dims, metrica, agg)))
        if not r.ok:
            raise RuntimeError("HTTP %s em %s" % (r.status, dims))
        sub = json_looker(r.text())["dataResponse"][0]["dataSubset"][0]
        if "dataset" not in sub or "tableDataset" not in sub["dataset"]:
            raise RuntimeError("resposta sem tabela em %s: %s" % (dims, json.dumps(sub)[:200]))
        return tabela(sub["dataset"]["tableDataset"])

    def _fechar_navegador(self):
        try:
            if self._br:
                self._br.close()
        except Exception:  # noqa
            pass
        self._br = None

    def fechar(self):
        self._fechar_navegador()
        try:
            self._pw.stop()
        except Exception:  # noqa
            pass


# ----------------------------------------------------------------------------------------------------------------------
# montagem dos dados agregados
# ----------------------------------------------------------------------------------------------------------------------
def limpa(nome):
    return nome.replace(", Brasil", "").strip() if nome else nome


def por_categoria(linhas, ordenar_por_nome=False, juntar_fora_do_padrao=None):
    out = [[limpa(c), num(n)] for c, n in linhas if c not in IGNORAR]
    if juntar_fora_do_padrao:
        padrao = [x for x in out if x[0].strip() in juntar_fora_do_padrao]
        resto = sum(x[1] for x in out if x[0].strip() not in juntar_fora_do_padrao)
        out = [[x[0].strip(), x[1]] for x in padrao] + ([["Outros", resto]] if resto else [])
    def chave_nome(x):
        t = "".join(ch for ch in x[0] if ch.isdigit())
        return (int(t) if t else 999, x[0])
    out.sort(key=chave_nome if ordenar_por_nome else (lambda x: -x[1]))
    return out


def extrair(fonte, opc_falha_soft):
    c = fonte.consulta
    d = {}
    d["totais"] = {
        "alunos_formados": num(c([], NOME, CONTA)[0][0]),              # contagem por certificado (critério do painel)
        "alunos_distintos": num(c([], NOME, CONTA_DISTINTO)[0][0]),    # nomes distintos (contagem; nenhum nome é lido)
        "estados": num(c([], F["estado"], CONTA_DISTINTO)[0][0]),
        "municipios_bi": num(c([], F["municipio"], CONTA_DISTINTO)[0][0]),   # o BI conta RAs do DF como município
        "escolas": num(c([], F["escola"], CONTA_DISTINTO)[0][0]),
        "meta_alunos": getattr(fonte, "meta", None),                      # meta do medidor do painel
    }
    d["por_estado"] = por_categoria(c([F["estado"]], NOME, CONTA))
    d["por_regiao"] = por_categoria(c([F["regiao"]], NOME, CONTA))
    d["por_curso"] = por_categoria(c([F["curso"]], NOME, CONTA))
    d["distribuicao"] = sorted(
        [[limpa(e), CORRECOES_MUNICIPIO.get(m, m), esc, cur, num(n)] for e, m, esc, cur, n in
         c([F["estado"], F["municipio"], F["escola"], F["curso"]], NOME, CONTA) if esc not in IGNORAR],
        key=lambda x: (x[0], x[1], x[2], x[3]))
    # gráficos opcionais: se um falhar no modo vivo, avisa mas não derruba (os totais acima são obrigatórios)
    avisos = []
    for chave, dim in (("por_sexo", "sexo"), ("por_raca", "raca"), ("por_pcd", "pcd"), ("por_serie", "serie"), ("por_idade", "idade"),
                       ("por_recorte", "recorte")):
        try:
            d[chave] = por_categoria(c([F[dim]], NOME, CONTA), ordenar_por_nome=(dim in ("idade", "serie")),
                                     juntar_fora_do_padrao=SEXO_PADRAO if dim == "sexo" else None)
        except Exception as e:  # noqa
            if not opc_falha_soft:
                raise
            avisos.append("%s: %s" % (chave, e))
    return d, avisos


def validar(d):
    """O que o painel mostra nos cards tem que bater com a soma das partes. Se não bater, não publica."""
    t = d["totais"]["alunos_formados"]
    erros = []
    for chave in ("por_estado", "por_regiao", "por_curso"):
        s = sum(n for _, n in d[chave])
        if abs(s - t) > max(5, t * 0.001):
            erros.append("%s soma %d, esperado %d" % (chave, s, t))
    s = sum(x[4] for x in d["distribuicao"])
    if abs(s - t) > max(5, t * 0.001):
        erros.append("distribuicao soma %d, esperado %d" % (s, t))
    if len({x[2] for x in d["distribuicao"]}) != d["totais"]["escolas"]:
        erros.append("escolas distintas na distribuição (%d) != KPI (%d)" % (len({x[2] for x in d['distribuicao']}), d["totais"]["escolas"]))
    nm = len({(x[0], x[1]) for x in d["distribuicao"]})
    if nm != d["totais"]["municipios_bi"]:
        erros.append("municípios na distribuição (%d) != KPI (%d)" % (nm, d["totais"]["municipios_bi"]))
    if not d["totais"].get("meta_alunos"):
        erros.append("meta do medidor não encontrada no relatório")
    if d["totais"]["alunos_distintos"] > t:
        erros.append("alunos distintos > alunos formados")
    return erros


def main():
    ap = argparse.ArgumentParser()
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--har")
    g.add_argument("--live", action="store_true")
    ap.add_argument("--saida", default="carreta-digital-bi.json")
    a = ap.parse_args()

    fonte = FonteHar(a.har) if a.har else FonteViva()
    try:
        ref_ms, quando = fonte.ref()
        dados, avisos = extrair(fonte, opc_falha_soft=True)
    finally:
        if hasattr(fonte, "fechar"):
            fonte.fechar()

    erros = validar(dados)
    if erros:
        print("ERRO DE VALIDAÇÃO - arquivo anterior mantido:\n  " + "\n  ".join(erros), file=sys.stderr)
        sys.exit(1)

    ref = datetime.datetime.fromtimestamp(ref_ms / 1000, BRT).strftime("%d/%m/%Y")
    agora = datetime.datetime.fromisoformat(quando.replace("Z", "+00:00")).astimezone(BRT)
    h = hashlib.sha256(json.dumps(dados, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()).hexdigest()

    atualizado = agora.strftime("%d/%m/%Y")
    if os.path.exists(a.saida):
        try:
            ant = json.load(open(a.saida, encoding="utf-8"))
            if ant.get("hash") == h:
                atualizado = ant.get("atualizado_em", atualizado)       # dados iguais -> mantém a data
                if ant.get("ref") == ref:
                    print("SEM MUDANÇAS (dados e data de referência iguais) - arquivo mantido.")
                    return
        except Exception:
            pass

    saida = {"versao": 1, "fonte": "Painel de Monitoramento - Carreta Digital (RBCIP / Looker Studio)",
             "ref": ref, "atualizado_em": atualizado, "extraido_em": agora.isoformat(timespec="seconds"),
             "hash": h, "avisos": avisos, "dados": dados}
    os.makedirs(os.path.dirname(os.path.abspath(a.saida)), exist_ok=True)
    tmp = a.saida + ".tmp"
    json.dump(saida, open(tmp, "w", encoding="utf-8"), ensure_ascii=False, indent=1)
    os.replace(tmp, a.saida)
    t = dados["totais"]
    print("OK ref=%s atualizado_em=%s | formados=%d distintos=%d estados=%d municipios_bi=%d escolas=%d%s" % (
        ref, atualizado, t["alunos_formados"], t["alunos_distintos"], t["estados"], t["municipios_bi"], t["escolas"],
        (" | avisos: %d" % len(avisos)) if avisos else ""))


if __name__ == "__main__":
    main()
