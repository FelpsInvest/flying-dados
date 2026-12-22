"""Robô de fundamentos da Flying Academy.

Baixa os dados abertos da CVM (DFP e cadastro), calcula por empresa e por ano:
lucro líquido dos controladores, LPA (já corrigido por desdobramentos e grupamentos),
receita, EBIT, patrimônio líquido e, no último ano, dívida líquida/EBITDA.
Junta os códigos de negociação (FCA) e grava dados/fundamentos.json.
Também lê no Yahoo Finance, por código, a cotação, os proventos de cada ano,
o dividend yield dos últimos 12 meses, o retorno total em 5 anos e a liquidez
(campo "mk"), para os critérios de dividendos do rank.

Roda no GitHub Actions, só com a biblioteca padrão do Python.
"""
import base64, csv, io, json, os, re, sys, time, unicodedata, urllib.request, zipfile
from datetime import datetime, timezone, date, timedelta

BASE = os.environ.get("CVM_BASE", "https://dados.cvm.gov.br/dados/CIA_ABERTA")
ANO_FIM = int(os.environ.get("ANO_FIM", datetime.now().year))
ANO_INI = int(os.environ.get("ANO_INI", 2010))
SAIDA = os.environ.get("SAIDA", "dados/fundamentos.json")
csv.field_size_limit(10**8)
MERCADO = os.environ.get("MERCADO", "1") != "0"
UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36"


def log(*a):
    print(*a, flush=True)


def baixa(url, tentativas=4, ua="robo-flying-academy/1.0"):
    if not url.startswith("http"):
        if not os.path.exists(url):
            return None
        with open(url, "rb") as f:
            return f.read()
    for t in range(tentativas):
        try:
            if not str(url).startswith("https://"):  # só baixa de endereço https (segurança)
                raise ValueError("endereço não permitido: " + str(url))
            req = urllib.request.Request(url, headers={"User-Agent": ua})
            with urllib.request.urlopen(req, timeout=180) as r:  # nosec B310 (endereço https conferido acima)
                return r.read()
        except urllib.error.HTTPError as e:
            if e.code == 404:
                return None
            log(f"  tentativa {t+1} falhou ({e}), {url}")
        except Exception as e:  # noqa
            log(f"  tentativa {t+1} falhou ({e}), {url}")
        time.sleep(5 * (t + 1))
    return None


def sem_acento(s):
    return unicodedata.normalize("NFD", s or "").encode("ascii", "ignore").decode().upper().strip()


def num(v):
    v = (v or "").strip()
    if not v:
        return None
    if "," in v and "." in v:
        v = v.replace(".", "").replace(",", ".")
    elif "," in v:
        v = v.replace(",", ".")
    try:
        return float(v)
    except ValueError:
        return None


def le_csv(dados):
    texto = dados.decode("latin-1")
    return list(csv.DictReader(io.StringIO(texto), delimiter=";"))


def col(linha, *padroes):
    """acha a coluna pelo nome, sem depender de maiúsculas ou pequenas mudanças"""
    for p in padroes:
        for k in linha.keys():
            if k and re.fullmatch(p, k.strip(), re.I):
                return k
    return None


def arquivo(z, trecho):
    for n in z.namelist():
        if trecho.lower() in n.lower():
            return le_csv(z.read(n))
    return []


def ultima_versao(linhas):
    """mantém só a versão mais nova de cada documento"""
    if not linhas:
        return linhas
    c_cnpj, c_ver = col(linhas[0], "CNPJ_CIA"), col(linhas[0], "VERSAO")
    melhor = {}
    for l in linhas:
        try:
            v = int(l.get(c_ver) or 0)
        except ValueError:
            v = 0
        k = l[c_cnpj]
        if v > melhor.get(k, -1):
            melhor[k] = v
    return [l for l in linhas if int(l.get(c_ver) or 0) == melhor[l[c_cnpj]]]


def ultimo(l):
    o = sem_acento(l.get("ORDEM_EXERC", ""))
    return o.startswith("ULTIMO")


def penultimo(l):
    return sem_acento(l.get("ORDEM_EXERC", "")).startswith("PENULTIMO")


def valor(l):
    v = num(l.get("VL_CONTA"))
    if v is None:
        return None
    return v * 1000 if sem_acento(l.get("ESCALA_MOEDA", "")) == "MIL" else v


def por_empresa(linhas):
    g = {}
    for l in linhas:
        g.setdefault(l["CNPJ_CIA"], []).append(l)
    return g


R_CONTROL = re.compile(r"ATRIBUID[OA]S? (AOS?|A) SOCIOS DA (EMPRESA )?CONTROLADORA")
R_LUCRO = re.compile(r"^LUCRO\s*/?\s*(OU\s+)?PREJUIZO\s+(LIQUIDO\s+)?(CONSOLIDADO\s+)?(DO|DOS)\s+(PERIODO|EXERCICIO)")


def lucro_de(rows, quem):
    """lucro dos controladores; se a linha vier zerada, usa o lucro total do período"""
    rs = [l for l in rows if quem(l)]
    cand = [l for l in rs if R_CONTROL.search(sem_acento(l["DS_CONTA"])) and l["CD_CONTA"].startswith("3.")]
    cand.sort(key=lambda l: len(l["CD_CONTA"]))
    for l in cand:
        v = valor(l)
        if v:
            return v
    cand = [l for l in rs if R_LUCRO.search(sem_acento(l["DS_CONTA"])) and l["CD_CONTA"].count(".") == 1]
    cand.sort(key=lambda l: l["CD_CONTA"], reverse=True)
    for l in cand:
        v = valor(l)
        if v:
            return v
    return None


def lpa_de(rows, quem):
    rs = [l for l in rows if quem(l) and l["CD_CONTA"].startswith("3.99")]
    basico = [l for l in rs if "BASIC" in sem_acento(l["DS_CONTA"]) or l["CD_CONTA"].startswith("3.99.01")]
    folhas = [l for l in (basico or rs) if l["CD_CONTA"].count(".") >= 3]
    for pref in (lambda d: "ON" in d.split() or "ORDIN" in d, lambda d: True):
        for l in sorted(folhas, key=lambda l: l["CD_CONTA"]):
            v = num(l.get("VL_CONTA"))
            if v and pref(sem_acento(l["DS_CONTA"])):
                return v
    return None


def conta(rows, quem, cod, regex=None):
    for l in rows:
        if quem(l) and l["CD_CONTA"] == cod and (not regex or re.search(regex, sem_acento(l["DS_CONTA"]))):
            return valor(l)
    return None


def soma_da(rows):
    s, achou = 0.0, False
    for l in rows:
        if ultimo(l) and l["CD_CONTA"].startswith("6.01.01.") and re.search(r"DEPRECIA|AMORTIZA|EXAUST", sem_acento(l["DS_CONTA"])):
            v = valor(l)
            if v is not None:
                s += abs(v)
                achou = True
    return s if achou else None


def processa_dfp(ano):
    dados = baixa(f"{BASE}/DOC/DFP/DADOS/dfp_cia_aberta_{ano}.zip")
    if not dados:
        log(f"DFP {ano}: não disponível")
        return {}
    z = zipfile.ZipFile(io.BytesIO(dados))
    pega = lambda nome: por_empresa(ultima_versao(arquivo(z, nome)))
    dre_c, dre_i = pega(f"DRE_con_{ano}"), pega(f"DRE_ind_{ano}")
    bpa_c, bpa_i = pega(f"BPA_con_{ano}"), pega(f"BPA_ind_{ano}")
    bpp_c, bpp_i = pega(f"BPP_con_{ano}"), pega(f"BPP_ind_{ano}")
    dfc_c, dfc_i = pega(f"DFC_MI_con_{ano}"), pega(f"DFC_MI_ind_{ano}")
    cap = {}
    for l in ultima_versao(arquivo(z, f"composicao_capital_{ano}")):
        ct = col(l, r"QT_ACAO_TOTAL_CAP_INTEGR")
        tt = col(l, r"QT_ACAO_TOTAL_TESOURO")
        tot, tes = num(l.get(ct)) if ct else None, num(l.get(tt)) if tt else None
        if tot:
            cap[l["CNPJ_CIA"]] = tot - (tes or 0)
    saida = {}
    for cnpj in set(dre_c) | set(dre_i):
        dre = dre_c.get(cnpj) or dre_i.get(cnpj)
        con = cnpj in dre_c
        if con and not lucro_de(dre, ultimo) and cnpj in dre_i and lucro_de(dre_i[cnpj], ultimo):
            dre, con = dre_i[cnpj], False
        bpa = (bpa_c if con else bpa_i).get(cnpj, [])
        bpp = (bpp_c if con else bpp_i).get(cnpj, [])
        dfc = (dfc_c if con else dfc_i).get(cnpj, [])
        r01 = next((l for l in dre if l["CD_CONTA"] == "3.01" and ultimo(l)), None)
        r05 = next((l for l in dre if l["CD_CONTA"] == "3.05" and ultimo(l)), None)
        fin = bool(
            (r01 and re.search(r"INTERMEDIA|PREMIO|SEGURO|RESSEGURO|PREVIDENCIA|CAPITALIZA", sem_acento(r01["DS_CONTA"])))
            or (r05 and "FINANCEIRO" not in sem_acento(r05["DS_CONTA"]))
        )
        divb = sum(v for v in [conta(bpp, ultimo, "2.01.04", "EMPRESTIMO"), conta(bpp, ultimo, "2.02.01", "EMPRESTIMO")] if v)
        caixa = sum(v for v in [conta(bpa, ultimo, "1.01.01"), conta(bpa, ultimo, "1.01.02")] if v)
        ebit = None if fin else conta(dre, ultimo, "3.05")
        da = None if fin else soma_da(dfc)
        saida[cnpj] = {
            "nome": dre[0].get("DENOM_CIA", "").strip(),
            "con": con,
            "lucro": lucro_de(dre, ultimo),
            "lucro_ant": lucro_de(dre, penultimo),
            "eps": lpa_de(dre, ultimo),
            "eps_ant": lpa_de(dre, penultimo),
            "receita": None if fin else conta(dre, ultimo, "3.01"),
            "ebit": ebit,
            "da": da,
            "pl": conta(bpp, ultimo, "2.03"),
            "divb": divb,
            "caixa": caixa,
            "fin": fin,
            "acoes": cap.get(cnpj),
            "lpa_desc": next((l["DS_CONTA"] for l in dre if l["CD_CONTA"] == "3.99"), ""),
        }
    log(f"DFP {ano}: {len(saida)} empresas")
    return saida


def processa_itr(dfp):
    """lucro dos últimos 12 meses: acumulado do ano + ano anterior fechado − acumulado do ano anterior"""
    for ano in (ANO_FIM, ANO_FIM - 1):
        # a CVM abre o arquivo DFP do ano corrente com poucas empresas (exercício fora do ano civil);
        # só considera o ano fechado quando a maioria já entregou o balanço anual
        if len(dfp.get(ano, {})) > 100:
            return {}
        if ano - 1 not in dfp:
            continue
        dados = baixa(f"{BASE}/DOC/ITR/DADOS/itr_cia_aberta_{ano}.zip")
        if not dados:
            continue
        z = zipfile.ZipFile(io.BytesIO(dados))
        res = {}
        for nome in (f"DRE_con_{ano}", f"DRE_ind_{ano}"):
            linhas = arquivo(z, nome)
            if not linhas:
                continue
            g = por_empresa(linhas)
            for cnpj, rows in g.items():
                if cnpj in res:
                    continue
                ref = max(l["DT_REFER"] for l in rows)
                rows = [l for l in rows if l["DT_REFER"] == ref]
                ver = max(int(l.get("VERSAO") or 0) for l in rows)
                rows = [l for l in rows if int(l.get("VERSAO") or 0) == ver]
                ytd = lucro_de(rows, lambda l: ultimo(l) and l.get("DT_INI_EXERC", "").startswith(f"{ano}-01-01"))
                ant = lucro_de(rows, lambda l: penultimo(l) and l.get("DT_INI_EXERC", "").startswith(f"{ano-1}-01-01"))
                if cnpj in dfp.get(ano, {}):
                    continue
                base = dfp[ano - 1].get(cnpj, {}).get("lucro")
                if ytd is not None and ant is not None and base is not None:
                    res[cnpj] = {"ano": ano, "ref": ref, "lucro": ytd + base - ant}
        log(f"ITR {ano}: lucro dos últimos 12 meses de {len(res)} empresas")
        return res
    return {}


def processa_fca():
    for ano in range(ANO_FIM, ANO_FIM - 3, -1):
        dados = baixa(f"{BASE}/DOC/FCA/DADOS/fca_cia_aberta_{ano}.zip")
        if not dados:
            continue
        z = zipfile.ZipFile(io.BytesIO(dados))
        vm = arquivo(z, f"valor_mobiliario_{ano}")
        if not vm:
            continue
        c = lambda *p: col(vm[0], *p)
        cc, ct, cv, cm = c(r"CNPJ_Companhia", r"CNPJ_CIA"), c(r"Codigo_Negociacao"), c(r"Valor_Mobiliario"), c(r"Mercado")
        cf, cs = c(r"Data_Fim_Negociacao"), c(r"Segmento")
        cil, cin = c(r"Data_Inicio_Listagem"), c(r"Data_Inicio_Negociacao")
        res = {}
        for l in vm:
            tk = sem_acento(l.get(ct, "")).replace(" ", "")
            if not re.fullmatch(r"[A-Z][A-Z0-9]{3}\d{1,2}", tk):
                continue
            if cv and re.search(r"DEBENTURE|NOTA|BONUS|DIREITO|RECIBO", sem_acento(l.get(cv, ""))):
                continue
            if cm and l.get(cm) and "BALCAO" in sem_acento(l.get(cm)):
                continue
            e = res.setdefault(l[cc], {"tk": set(), "seg": "", "ini": []})
            e["tk"].add(tk)
            seg = (l.get(cs) or "").strip() if cs else ""
            if seg and len(seg) > len(e["seg"]):
                e["seg"] = seg
            for k in (cil, cin):
                d = (l.get(k) or "").strip() if k else ""
                if re.match(r"\d{4}-\d{2}-\d{2}", d):
                    e["ini"].append(d)
        log(f"FCA {ano}: {len(res)} empresas com código de negociação")
        return res
    log("FCA: nenhum arquivo encontrado")
    return {}


def processa_cadastro():
    dados = baixa(f"{BASE}/CAD/DADOS/cad_cia_aberta.csv")
    if not dados:
        return {}
    res = {}
    for l in le_csv(dados):
        cc = col(l, r"CNPJ_CIA")
        if not cc:
            continue
        res[l[cc]] = {
            "nome": (l.get("DENOM_COMERC") or l.get("DENOM_SOCIAL") or "").strip(),
            "setor": (l.get("SETOR_ATIV") or "").strip(),
            "sit": sem_acento(l.get("SIT", "")),
            "reg": (l.get("DT_REG") or "").strip(),
        }
    log(f"Cadastro: {len(res)} companhias")
    return res


def serie_lpa(anos, por_ano, acoes_ult):
    """LPA de cada ano na base de ações de hoje.
    A DFP de cada ano traz o LPA do ano e do ano anterior já corrigidos pelos desdobramentos
    daquele ano. Encadeando essas razões de trás para a frente, a série inteira fica comparável."""
    lpa = {}
    u = anos[-1]
    d = por_ano[u]
    base = None
    if d["eps"]:
        base = d["eps"]
        if acoes_ult and d["lucro"]:
            r = (d["lucro"] / d["eps"]) / acoes_ult
            if 300 < r < 3000:
                base = d["eps"] * 1000
            elif 0.0003 < r < 0.003:
                base = d["eps"] / 1000
    elif acoes_ult and d["lucro"] is not None:
        base = d["lucro"] / acoes_ult
    if base is None:
        return {}
    lpa[u] = base
    fator = base / d["eps"] if d["eps"] else None
    for i in range(len(anos) - 1, 0, -1):
        a, b = anos[i], anos[i - 1]
        da, db = por_ano[a], por_ano[b]
        if fator is None:
            break
        # LPA do ano anterior, na base da DFP do ano atual
        if da.get("eps_ant") is not None:
            lpa[b] = da["eps_ant"] * fator
        elif db.get("eps") is not None:
            lpa[b] = db["eps"] * fator
        else:
            break
        # fator para levar a DFP do ano anterior para a base de hoje
        if db.get("eps") and da.get("eps_ant") and (db["eps"] > 0) == (da["eps_ant"] > 0):
            k = da["eps_ant"] / db["eps"]
            fator = fator * (k if 0.02 < k < 50 else 1)
    return lpa



def yahoo_acao(tk):
    """cotação mensal de 10 anos e proventos (dividendos e JCP) de uma ação, no Yahoo Finance"""
    if not re.fullmatch(r"[A-Z0-9]{4,6}", tk):
        return None
    u = f"https://query1.finance.yahoo.com/v8/finance/chart/{tk}.SA?range=10y&interval=1mo&events=div%2Csplit"
    d = baixa(u, tentativas=2, ua=UA)
    if not d:
        return None
    try:
        r = json.loads(d)["chart"]["result"][0]
    except Exception:  # noqa
        return None
    ts = r.get("timestamp") or []
    q = ((r.get("indicators") or {}).get("quote") or [{}])[0]
    fe, vo = q.get("close") or [], q.get("volume") or []
    pts = [(datetime.fromtimestamp(t, timezone.utc).date().isoformat(), c) for t, c in zip(ts, fe) if c]
    mes = date.today().isoformat()[:7]  # o mês em andamento tem volume parcial: fica de fora
    giro = [c * v for t, c, v in zip(ts, fe, vo) if c and v and datetime.fromtimestamp(t, timezone.utc).date().isoformat()[:7] != mes][-6:]
    div = sorted((datetime.fromtimestamp(v["date"], timezone.utc).date().isoformat(), float(v["amount"]))
                 for v in ((r.get("events") or {}).get("dividends") or {}).values() if v.get("amount"))
    spl = [(datetime.fromtimestamp(v["date"], timezone.utc).date().isoformat(), v["numerator"] / v["denominator"])
           for v in ((r.get("events") or {}).get("splits") or {}).values() if v.get("numerator") and v.get("denominator")]
    return pts, div, ((sum(giro) / len(giro) / 21 / 1e6) if giro else None), spl


# ---------------- proventos declarados, pela base pública da B3 ----------------
B3_URL = "https://sistemaswebb3-listados.b3.com.br/listedCompaniesProxy/CompanyCall/GetListedSupplementCompany/"
_B3 = {}
B3_CONTA = {"ok": 0, "falhou": 0, "seguidas": 0}


def b3_lista(emissor):
    if emissor in _B3:
        return _B3[emissor]
    arg = base64.b64encode(json.dumps({"issuingCompany": emissor, "language": "pt-br"}).encode()).decode()
    lista = []
    if B3_CONTA["seguidas"] >= 25:  # B3 fora do ar ou bloqueando: não insiste, fica o Yahoo
        _B3[emissor] = lista
        return lista
    for t in range(2):
        try:
            req = urllib.request.Request(B3_URL + arg, headers={"User-Agent": UA, "Accept": "application/json", "Referer": "https://sistemaswebb3-listados.b3.com.br/"})
            with urllib.request.urlopen(req, timeout=20) as resp:
                j = json.loads(resp.read().decode("utf-8", "replace"))
            if isinstance(j, str):
                j = json.loads(j)
            j = j[0] if isinstance(j, list) and j else j
            lista = (j or {}).get("cashDividends") or [] if isinstance(j, dict) else []
            break
        except Exception:  # noqa
            time.sleep(2 * (t + 1))
    B3_CONTA["ok" if lista else "falhou"] += 1
    B3_CONTA["seguidas"] = 0 if lista else B3_CONTA["seguidas"] + 1
    _B3[emissor] = lista
    return lista


def b3_proventos(tk, splits):
    """(data com, valor) de cada provento da classe da ação, já ajustado por desdobramentos posteriores"""
    m = re.fullmatch(r"([A-Z0-9]{4})(\d{1,2})", tk)
    if not m:
        return []
    classe = {"3": "ACNOR", "4": "ACNPR", "5": "ACNPA", "6": "ACNPB", "7": "ACNPC", "8": "ACNPD", "11": "CDAM"}.get(m.group(2))
    if not classe:
        return []
    vistos, saida = set(), []
    for x in b3_lista(m.group(1)):
        isin = str(x.get("isinCode") or x.get("assetIssued") or "")
        if not isin[6:].startswith(classe):
            continue
        if str(x.get("label") or "").upper().startswith("REST CAP"):
            continue  # devolução de capital aos sócios não é dividendo (ex.: WEST3 aparecia com DY de 162%)
        d = re.match(r"(\d{2})/(\d{2})/(\d{4})", str(x.get("lastDatePrior") or ""))
        try:
            v = float(str(x.get("rate") or "").replace(".", "").replace(",", "."))
        except ValueError:
            continue
        chave = (isin, x.get("label"), x.get("rate"), x.get("lastDatePrior"), x.get("paymentDate"))
        if not d or v <= 0 or chave in vistos:
            continue
        vistos.add(chave)
        com = f"{d.group(3)}-{d.group(2)}-{d.group(1)}"
        for quando, fator in splits:
            if quando > com:
                v /= fator
        saida.append((com, v))
    return sorted(saida)


def mercado_acao(tk):
    y = yahoo_acao(tk)
    if not y or len(y[0]) < 12:
        return None
    pts, div, liq, spl = y
    px = pts[-1][1]
    hoje = date.fromisoformat(pts[-1][0])
    # os pontos do Yahoo são mensais (dia 1 do mês): a janela de 12 meses conta a partir de hoje, não do início do mês
    um_ano = (date.today() - timedelta(days=365)).isoformat()
    d12 = sum(v for d, v in div if d > um_ano)
    # retorno total em 5 anos: cotação com os proventos reinvestidos (mesma conta dos FIIs)
    adj = [[d, c] for d, c in pts]
    for dd, v in sorted(div, reverse=True):
        idx = max((i for i, (d, _) in enumerate(pts) if d < dd), default=None)
        if idx is None:
            continue
        f = 1 - v / pts[idx][1]
        if 0 < f < 1:
            for k in range(idx + 1):
                adj[k][1] *= f
    alvo = f"{hoje.year - 5}{pts[-1][0][4:]}"
    base = [p for p in adj if p[0] <= alvo]
    rt = None
    if base:
        anos = (hoje - date.fromisoformat(base[-1][0])).days / 365.25
        if anos >= 4.5 and base[-1][1] > 0:
            rt = ((adj[-1][1] / base[-1][1]) ** (1 / anos) - 1) * 100
    rend = {}
    for d, v in div:
        rend[d[:4]] = rend.get(d[:4], 0) + v
    # dividendos: a B3 é a fonte oficial (o Yahoo às vezes vem sem os pagamentos); sem resposta dela, fica o Yahoo
    fonte = "yahoo"
    hj = date.today().isoformat()
    b3 = b3_proventos(tk, spl)
    if any(d >= (date.today() - timedelta(days=400)).isoformat() for d, v in b3):
        fonte = "b3"
        d12 = sum(v for d, v in b3 if um_ano <= d <= hj)
        # no histórico por ano, a B3 só substitui os anos que ela cobre desde o começo
        for ano in (str(date.today().year - 1), str(date.today().year)):
            if b3[0][0] < ano + "-01-01":
                soma = sum(v for d, v in b3 if d[:4] == ano)
                if soma > 0:
                    rend[ano] = soma
    return {"dyf": fonte, "px": round(px, 4), "dy": round(d12 / px * 100, 2) if px else None, "rt5": None if rt is None else round(rt, 2),
            "rend": {k: round(v, 4) for k, v in sorted(rend.items())}, "liq": None if liq is None else round(liq, 3)}

def main():
    anos_dfp = {}
    for ano in range(ANO_INI, ANO_FIM + 1):
        d = processa_dfp(ano)
        if d:
            anos_dfp[ano] = d
    if not anos_dfp:
        log("Nenhuma DFP baixada. Parando.")
        sys.exit(1)
    itr = processa_itr(anos_dfp)
    fca = processa_fca()
    cad = processa_cadastro()
    todos = sorted(anos_dfp)
    emp = []
    fora = {}
    for cnpj in sorted(set().union(*[set(v) for v in anos_dfp.values()])):
        f = fca.get(cnpj)
        nome = cad.get(cnpj, {}).get("nome") or next(anos_dfp[a][cnpj]["nome"] for a in todos if cnpj in anos_dfp[a])
        if not f or not f["tk"]:
            fora[nome] = "sem código de negociação no FCA"
            continue
        anos = [a for a in todos if cnpj in anos_dfp[a] and anos_dfp[a][cnpj]["lucro"] is not None]
        if len(anos) < 2:
            fora[nome] = f"só {len(anos)} ano(s) com lucro identificado"
            continue
        por_ano = {a: anos_dfp[a][cnpj] for a in anos}
        ult = por_ano[anos[-1]]
        lpa = serie_lpa(anos, por_ano, ult.get("acoes"))
        mi = lambda v: None if v is None else round(v / 1e6, 2)
        a = {str(x): [mi(por_ano[x]["lucro"]), None if x not in lpa else round(lpa[x], 4), mi(por_ano[x]["receita"]), mi(por_ano[x]["ebit"]), mi(por_ano[x]["pl"])] for x in anos}
        ebitda = None if ult["fin"] or ult["ebit"] is None else ult["ebit"] + (ult["da"] or 0)
        dl = None
        if not ult["fin"] and ebitda:
            divliq = (ult["divb"] or 0) - (ult["caixa"] or 0)
            dl = round(divliq / ebitda, 2) if ebitda > 0 else (round(divliq / ebitda, 2) if divliq < 0 else 99)
        c = cad.get(cnpj, {})
        ini = sorted(f["ini"])
        emp.append({
            "cnpj": cnpj,
            "n": c.get("nome") or ult["nome"],
            "setor": c.get("setor", ""),
            "seg": f["seg"],
            "ipo": ini[0][:10] if ini else None,
            "fin": 1 if ult["fin"] else 0,
            "con": 1 if ult["con"] else 0,
            "tk": sorted(f["tk"]),
            "ult": anos[-1],
            "acoes": ult.get("acoes"),
            "dl": dl,
            "ebitda": mi(ebitda),
            "divliq": mi((ult["divb"] or 0) - (ult["caixa"] or 0)) if not ult["fin"] else None,
            "da_ok": 1 if ult["da"] else 0,
            "ttm": None if cnpj not in itr else {"ano": itr[cnpj]["ano"], "ref": itr[cnpj]["ref"], "lucro": mi(itr[cnpj]["lucro"])},
            "a": a,
        })
    if MERCADO:
        n_ok = 0
        for e in emp:
            for t in e["tk"]:
                m = mercado_acao(t)
                if m:
                    e.setdefault("mk", {})[t] = m
                    n_ok += 1
                time.sleep(0.25)
        log(f"Yahoo: cotação e proventos de {n_ok} códigos")
    os.makedirs(os.path.dirname(SAIDA) or ".", exist_ok=True)
    out = {
        "gerado": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "fonte": "CVM, dados abertos (DFP, FCA e cadastro); proventos e cotação: Yahoo Finance",
        "colunas": ["lucro_mi", "lpa", "receita_mi", "ebit_mi", "pl_mi"],
        "emp": emp,
    }
    with open(SAIDA, "w", encoding="utf-8") as fh:
        json.dump(out, fh, ensure_ascii=False, separators=(",", ":"))
    log(f"Gravado {SAIDA}: {len(emp)} empresas, {os.path.getsize(SAIDA)//1024} KB")
    # conferência: alguns nomes conhecidos, para comparar com os balanços publicados
    resumo = ["| Ticker | Último ano | Lucro (R$ mi) | LPA | Dív. líq./EBITDA | Segmento | Listagem | Lucro 12 meses |", "|---|---|---|---|---|---|---|---|"]
    for t in ["CXSE3", "ITUB3", "WEGE3", "PETR4", "BBAS3", "EGIE3", "RADL3", "TAEE11"]:
        e = next((x for x in emp if t in x["tk"]), None)
        if e:
            u = e["a"][str(e["ult"])]
            tt = e.get("ttm") or {}
            resumo.append(f"| {t} | {e['ult']} | {u[0]} | {u[1]} | {e['dl']} | {e['seg']} | {e['ipo']} | {tt.get('lucro')} até {tt.get('ref')} |")
        else:
            resumo.append(f"| {t} | não encontrado | | | | | |")
    resumo += ["", "**Escala do LPA declarada (linha 3.99) em algumas empresas:**", ""]
    for t in ["CXSE3", "ITUB3", "WEGE3", "ABEV3", "TAEE11"]:
        e = next((x for x in emp if t in x["tk"]), None)
        if e:
            resumo.append(f"- {t}: {anos_dfp[e['ult']][e['cnpj']].get('lpa_desc', '')}")
    alvo = re.compile(r"ITAUSA|B3 S|BRASIL BOLSA|KLABIN|AMBEV|VALE|SUZANO|GERDAU|ELETROBRAS|AXIA|EQUATORIAL|TOTVS|EMBRAER")
    resumo += ["", "**Empresas conhecidas que ficaram de fora:**", ""]
    resumo += [f"- {n}: {m}" for n, m in sorted(fora.items()) if alvo.search(sem_acento(n))] or ["- nenhuma"]
    resumo += ["", f"Total fora do arquivo: {len(fora)}"]
    resumo += ["", f"Proventos pela B3: {B3_CONTA['ok']} empresas responderam, {B3_CONTA['falhou']} sem resposta (nessas vale o Yahoo)"]
    texto = "\n".join(resumo)
    log(texto)
    if os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as fh:
            fh.write("## Conferência dos fundamentos\n\n" + texto + "\n")


if __name__ == "__main__":
    main()
