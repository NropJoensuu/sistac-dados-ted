"""
Coleta os TEDs do CNPq na API pública do TransfereGov e grava JSON em dados/.

Mesma lógica de cargaTED() do sistac (project/ted/services.py): filtra os
planos de ação por sigla_unidade_descentralizada=CNPq no servidor e junta os
programas e termos de execução correspondentes. Só dados públicos da API.

Fonte: API nova do TransfereGov (documentação em {API_BASE}/docs). A antiga
(api.transferegov.gestao.gov.br/ted) continua respondendo, mas parou de receber
dados: em 2026-12-28 tinha 301 planos do CNPq, contra 333 na nova.

Desde a ADR 0009 (passo c), grava também o detalhe das notas de crédito
(ted_nc.json, uma linha por evento) e das programações financeiras (ted_pf.json).
"""

import hashlib
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor

API_BASE = 'https://api-publica.transferegov.gestao.gov.br/ted'
UNIDADE_CNPQ = 'CNPq'
PASTA = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'dados')

# Campos gravados em plano_acao.json, programa.json e termo_execucao.json
CAMPOS_PLANO = [
    'id_plano_acao', 'sq_instrumento', 'aa_instrumento', 'aa_ano_plano_acao', 'id_programa',
    'tx_situacao_plano_acao', 'tx_objeto_plano_acao', 'unidade_descentralizada',
    'vl_beneficiario_especifico', 'vl_chamamento_publico', 'vl_total_plano_acao',
    'dt_inicio_vigencia', 'dt_fim_vigencia',
]
CAMPOS_PROGRAMA = [
    'id_programa', 'tx_codigo_programa', 'tx_nome_programa',
    'unidade_descentralizadora', 'sigla_unidade_descentralizadora',
]
CAMPOS_TERMO = [
    'id_plano_acao', 'tx_situacao_termo', 'dt_assinatura_termo',
    'tx_numero_ns_termo', 'tx_num_processo_sei',
]

# Prefixo da chave das notas de 2026 em diante: os ids recomeçaram do zero na API nova e,
# sem ele, repetiriam a chave {id_nota}-{n} das notas até 2025.
PREFIXO_NC = 'N'

# Operações das notas de 2026 em diante que reduzem o crédito do TED: entram com valor negativo.
OPERACOES_NEGATIVAS = {'ANULACAO', 'DEVOLUCAO'}

# tx_descricao_nota_nova e tx_observacao_programacao ficam de fora de propósito: são texto
# livre e trazem nomes de pessoas, e este repositório é público (ADR 0009, critério 2).

TENTATIVAS = 4


PAGINA = 1000  # máximo aceito pela API
PARALELAS = 4  # páginas buscadas ao mesmo tempo


def consulta(recurso, chave, **filtros):
    """
    Busca todas as páginas do recurso. `chave` é o id único do registro, usado
    para conferir se a paginação não perdeu nem repetiu linhas.
    """
    def pagina(n):
        return _chamada(recurso, dict(filtros, pagina=n, tamanho_da_pagina=PAGINA))

    primeira = pagina(1)
    dados = list(primeira['data'])
    with ThreadPoolExecutor(PARALELAS) as executor:
        for resposta in executor.map(pagina, range(2, primeira['total_pages'] + 1)):
            dados += resposta['data']
    unicos = len({d[chave] for d in dados})
    if not len(dados) == unicos == primeira['total_items']:
        sys.exit(f"{recurso}: a API informou {primeira['total_items']} registros, mas vieram "
                 f'{len(dados)} ({unicos} distintos); arquivos mantidos.')
    return dados


def so_de(dados, campo, ids):
    """Mantém os registros cujo `campo` está em `ids` (a API não filtra por lista de ids)."""
    ids = set(ids)
    return [d for d in dados if d[campo] in ids]


def _codigo(valor, tamanho=0):
    """
    Refaz um código numérico: a API nova perde os zeros à esquerda e às vezes
    acrescenta ".0" ("0172024307" vem "172024307"; "3050000091", "3050000091.0").
    """
    valor = (valor or '').strip().removesuffix('.0')
    return valor.zfill(tamanho) if valor.isdigit() else valor or None


def le(nome):
    with open(os.path.join(PASTA, nome), encoding='utf-8') as f:
        return json.load(f)


def conserva_texto(novos, arquivo, chave, campos):
    """
    Mantém o texto já gravado quando só os espaços mudaram. A API nova devolve os
    textos sem as quebras de linha, o que juntaria os parágrafos dos TEDs já coletados.
    """
    anteriores = {d[chave]: d for d in le(arquivo)}
    for novo in novos:
        anterior = anteriores.get(novo[chave], {})
        for c in campos:
            if novo[c] and anterior.get(c) and ''.join(novo[c].split()) == ''.join(anterior[c].split()):
                novo[c] = anterior[c]


def recorta(dados, campos):
    return [{c: d.get(c) for c in campos} for d in dados]


def achata(dados, grupo):
    """Traz para o nível do registro os campos que a API devolve dentro de `grupo`."""
    return [{**d, **(d.get(grupo) or {})} for d in dados]


def _numero(texto):
    """Valor inteiro sem o ".0", para o HashAPI não mudar só pela forma de escrever o número."""
    valor = float(texto)
    return int(valor) if valor.is_integer() else valor


def _chamada(recurso, params):
    url = f'{API_BASE}/{recurso}?{urllib.parse.urlencode(params)}'
    req = urllib.request.Request(url, headers={'Accept': 'application/json',
                                               'User-Agent': 'sistac-dados-ted'})
    # a API do TransfereGov oscila (timeout, 502/503); tenta de novo com espera
    # crescente antes de desistir, para uma instabilidade curta não custar o dia
    for tentativa in range(1, TENTATIVAS + 1):
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                return json.load(resp, parse_float=_numero)
        except (urllib.error.URLError, TimeoutError, json.JSONDecodeError) as erro:
            if tentativa == TENTATIVAS:
                raise
            espera = 30 * tentativa
            print(f'{recurso}: falha na tentativa {tentativa} ({erro}); nova tentativa em {espera}s')
            time.sleep(espera)


def grava(nome, dados, chave):
    # ordena pela chave para o diff diário mostrar só o que mudou de fato
    dados = sorted(dados, key=lambda d: d.get(chave) or 0)
    caminho = os.path.join(PASTA, nome)
    with open(caminho, 'w', encoding='utf-8') as f:
        json.dump(dados, f, ensure_ascii=False, indent=1)
        f.write('\n')
    return len(dados)


def grava_status(data_fonte):
    """
    Grava status.json, lido por confere_fonte.py: a data que a API informa e o último dia em que
    os TEDs coletados mudaram. A segunda data pega o caso em que a API responde, mas parou no tempo.
    """
    caminho = os.path.join(PASTA, 'status.json')
    anterior = le('status.json') if os.path.exists(caminho) else {}
    resumo = hashlib.sha1()
    for nome in ('ted.json', 'ted_nc.json', 'ted_pf.json'):
        with open(os.path.join(PASTA, nome), 'rb') as f:
            resumo.update(f.read())
    mudou = resumo.hexdigest() != anterior.get('hash_dados')
    status = {
        'data_fonte': data_fonte,
        'ultima_mudanca': data_fonte[:10] if mudou else anterior['ultima_mudanca'],
        'hash_dados': resumo.hexdigest(),
    }
    with open(caminho, 'w', encoding='utf-8') as f:
        json.dump(status, f, indent=1)
        f.write('\n')


def main():
    planos = recorta(consulta('planos-acao', 'id_plano_acao', sigla_unidade_descentralizada=UNIDADE_CNPQ),
                     CAMPOS_PLANO)
    if not planos:
        # API fora do ar ou resposta vazia: não sobrescreve os arquivos do dia anterior
        sys.exit('API retornou 0 planos; arquivos mantidos.')
    ids_plano = [p['id_plano_acao'] for p in planos]

    programas = recorta(so_de(consulta('programas', 'id_programa'),
                              'id_programa', [p['id_programa'] for p in planos]), CAMPOS_PROGRAMA)
    termos = recorta(achata(so_de(consulta('termos-execucao', 'id_termo'), 'id_plano_acao', ids_plano),
                            'formalizacao_termo_execucao'), CAMPOS_TERMO)

    # financeiro recebido (PF): programações financeiras do plano + valores e fontes (trf)
    programacoes = so_de(consulta('programacoes-financeiras', 'id_programacao'), 'id_plano_acao', ids_plano)
    repasses = so_de(consulta('programacoes-financeiras-trf', 'id_item_trf'),
                     'id_programacao', [pf['id_programacao'] for pf in programacoes])

    # Notas de crédito. A API nova separa as emitidas até 2025 (notas-credito + eventos) das de
    # 2026 em diante (notas-credito-novas + itens-contabilizacao + celulas-orcamentarias).
    # As linhas até 2025 são mantidas como estão em ted_nc.json: não mudam mais, e a API nova
    # as devolve sem a fonte de recurso quando ela tem letras (277 de 1.603 eventos).
    notas_ate_2025 = so_de(consulta('notas-credito', 'id_nota'), 'id_plano_acao', ids_plano)
    notas = so_de(consulta('notas-credito-novas', 'id_nota_nova'), 'id_plano_acao', ids_plano)
    itens = so_de(consulta('itens-contabilizacao', 'id_item_contabilizacao_nota_nova'),
                  'id_nota_nova', [n['id_nota_nova'] for n in notas])
    celulas = so_de(consulta('celulas-orcamentarias', 'id_celula_orcamentaria_item_contabilizacao'),
                    'id_item_contabilizacao_nota_nova', [i['id_item_contabilizacao_nota_nova'] for i in itens])
    linhas_ate_2025 = [l for l in le('ted_nc.json') if not l['Title'].startswith(PREFIXO_NC)]
    if {n['id_nota'] for n in notas_ate_2025} - {l['IdNota'] for l in linhas_ate_2025}:
        sys.exit('A API trouxe nota de crédito até 2025 que não está em ted_nc.json; arquivos mantidos.')

    fonte = _chamada('data-atualizacao', {})['data_ultima_atualizacao']

    for p in programas:
        p['tx_codigo_programa'] = _codigo(p['tx_codigo_programa'], 14)
    for t in repasses:
        t['cd_fonte_recurso_trf'] = _codigo(t['cd_fonte_recurso_trf'], 10)
    conserva_texto(planos, 'plano_acao.json', 'id_plano_acao', ['tx_objeto_plano_acao'])
    conserva_texto(programas, 'programa.json', 'id_programa', ['tx_nome_programa'])
    conserva_texto(termos, 'termo_execucao.json', 'id_plano_acao', ['tx_num_processo_sei'])

    os.makedirs(PASTA, exist_ok=True)
    print('planos:', grava('plano_acao.json', planos, 'id_plano_acao'))
    print('programas:', grava('programa.json', programas, 'id_programa'))
    print('termos:', grava('termo_execucao.json', termos, 'id_plano_acao'))
    print('programações financeiras:', len(programacoes), '| repasses:', len(repasses))
    print('notas de crédito até 2025:', len(notas_ate_2025), '| de 2026 em diante:', len(notas))
    print('ted:', grava('ted.json', une_ted(planos, programas, termos, programacoes, repasses,
                                          resumo_nc(notas_ate_2025, notas)), 'IdPlanoAcao'))
    print('ted_nc:', grava('ted_nc.json', linhas_ate_2025 + linhas_nc(notas, itens, celulas), 'Title'))
    print('ted_pf:', grava('ted_pf.json', linhas_pf(programacoes, repasses), 'Title'))
    grava_status(fonte)


def une_ted(planos, programas, termos, programacoes, repasses, nc):
    """
    Junta plano + programa + termo num registro por plano de ação, já com os
    nomes das colunas da lista TED do SharePoint (docs/03-mvp-ted.md §4.4 do
    sistac-vnext). Assim o fluxo do Power Automate só lê um arquivo e não
    precisa cruzar as três tabelas. `HashAPI` permite ao fluxo atualizar só
    os itens que mudaram.
    """
    prog_por_id = {p['id_programa']: p for p in programas}
    termo_por_plano = {t['id_plano_acao']: t for t in termos}  # 1:1 (v0.3)
    fin = _financeiro(programacoes, repasses)
    registros = []
    for p in planos:
        prog = prog_por_id.get(p.get('id_programa'), {})
        termo = termo_por_plano.get(p['id_plano_acao'], {})
        if p.get('sq_instrumento'):
            rotulo = f"TED {p['sq_instrumento']}/{p.get('aa_instrumento') or ''}".rstrip('/')
        else:
            rotulo = f"Plano {p['id_plano_acao']} (sem número)"
        reg = {
            'Title': rotulo,
            'IdPlanoAcao': p['id_plano_acao'],
            'NumeroTED': p.get('sq_instrumento'),
            'AnoInstrumento': p.get('aa_instrumento'),
            'Ano': p.get('aa_ano_plano_acao'),
            'SituacaoPlano': p.get('tx_situacao_plano_acao'),
            'Objeto': p.get('tx_objeto_plano_acao'),
            'UnidadeDescentralizada': p.get('unidade_descentralizada'),
            'ValorBeneficiarioEspecifico': p.get('vl_beneficiario_especifico'),
            'ValorChamamentoPublico': p.get('vl_chamamento_publico'),
            'ValorTotal': p.get('vl_total_plano_acao'),
            'VigenciaInicio': p.get('dt_inicio_vigencia'),
            'VigenciaFim': p.get('dt_fim_vigencia'),
            'IdProgramaTED': p.get('id_programa'),
            'CodigoProgramaTED': prog.get('tx_codigo_programa'),
            'NomeProgramaTED': prog.get('tx_nome_programa'),
            'UnidadeDescentralizadora': prog.get('unidade_descentralizadora'),
            'SiglaUnidadeDescentralizadora': prog.get('sigla_unidade_descentralizadora'),
            'SituacaoTermo': termo.get('tx_situacao_termo'),
            'DataAssinatura': termo.get('dt_assinatura_termo'),
            'NumeroNSTermo': termo.get('tx_numero_ns_termo'),
            'ReferenciaExterna': termo.get('tx_num_processo_sei'),
            **fin.get(p['id_plano_acao'], VAZIO_FIN),
            **nc.get(p['id_plano_acao'], VAZIO_NC),
        }
        for campo in ('DataUltimaPF', 'DataUltimaNC'):
            if reg[campo] and not _data_valida(reg[campo]):
                reg[campo] = None
        # A API já trouxe data com ano inválido (DataAssinatura "0232-12-21" no
        # plano 1876, em 2026-10-18) e o SharePoint recusa datas antes de 1900.
        # Data fora da faixa vira vazia e o valor original fica em AvisoDados.
        avisos = []
        for campo in ('VigenciaInicio', 'VigenciaFim', 'DataAssinatura'):
            valor = reg[campo]
            if valor and not _data_valida(valor):
                avisos.append(f'{campo} inválida na API: {valor}')
                reg[campo] = None
        reg['AvisoDados'] = '; '.join(avisos) or None
        registros.append(_com_hash(reg))
    return registros


def _data_valida(valor):
    return '1900' <= valor[:4] <= '2100'


def _com_hash(reg):
    reg['HashAPI'] = hashlib.sha1(json.dumps(reg, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return reg


def _data(valor, campo, avisos):
    """Data ISO (AAAA-MM-DD); fora da faixa do SharePoint vira vazia e vai para o aviso."""
    if not valor:
        return None
    if not _data_valida(valor):
        avisos.append(f'{campo} inválida na API: {valor}')
        return None
    return valor[:10]


def _distintos(valores):
    # a API mistura trf003/TRF003 e traz espaço sobrando
    return ', '.join(sorted({v.strip().upper() for v in valores if v and v.strip()})) or None


def linhas_nc(notas, itens, celulas):
    """
    Uma linha por célula orçamentária das notas de crédito de 2026 em diante (lista TED_NotaCredito).
    Item com detalhamento traz o mesmo valor duas vezes, na célula ORIGEM e na DESTINO: fica a
    DESTINO, que tem a natureza de despesa detalhada. A operação (DESCENTRALIZACAO, DEVOLUCAO ou
    ANULACAO) ocupa CodigoEvento, porque estas notas não têm evento. Anulação e devolução entram com valor
    negativo (ADR 0014 e ADR 0018).
    """
    por_item = {}
    for c in celulas:
        por_item.setdefault(c['id_item_contabilizacao_nota_nova'], []).append(c)
    por_nota = {}
    for i in itens:
        do_item = por_item.get(i['id_item_contabilizacao_nota_nova'], [])
        destino = [c for c in do_item if c['tx_tipo_celula_orcamentaria'] == 'DESTINO']
        por_nota.setdefault(i['id_nota_nova'], []).extend(destino or do_item)
    linhas = []
    for nota in notas:
        operacao = nota.get('tx_operacao_nota_nova')
        do_nota = sorted(por_nota.get(nota['id_nota_nova'], []),
                         key=lambda c: c['id_celula_orcamentaria_item_contabilizacao'])
        for n, c in enumerate(do_nota or [{}], 1):
            avisos = []
            natureza = c.get('natureza_despesa_celula') or {}
            valor = c.get('vl_valor_celula_orcamentaria')
            reg = {
                'Title': f"{PREFIXO_NC}{nota['id_nota_nova']}-{n}",
                'IdPlanoAcao': nota['id_plano_acao'],
                'IdNota': nota['id_nota_nova'],
                'NumeroNC': nota.get('tx_numero_nota_nova'),
                'DataEmissao': _data(nota.get('dt_emissao_nota_nova'), 'DataEmissao', avisos),
                'SituacaoNC': nota.get('tx_situacao_nota_nova'),
                'UGEmitente': nota.get('cd_ug_emitente_nota_nova'),
                'UGFavorecida': nota.get('cd_ug_favorecida_nota_nova'),
                'CodigoEvento': operacao,
                'NaturezaDespesa': ' – '.join(v for v in (natureza.get('codigo_natureza'),
                                                          natureza.get('descricao_natureza')) if v) or None,
                'FonteRecurso': _codigo(c.get('cd_fonte_recurso_celula_orcamentaria'), 10),
                'PlanoInterno': _codigo(c.get('cd_plano_interno_celula_orcamentaria')),
                'PTRES': _codigo(c.get('cd_ptres_celula_orcamentaria'), 6),
                'UGResponsavel': _codigo(c.get('cd_ug_responsavel_celula_orcamentaria'), 6),
                'EsferaOrcamentaria': (c.get('esfera_orcamentaria_celula') or {}).get('nome_esfera_orcamentaria'),
                'Valor': -abs(valor) if valor and operacao in OPERACOES_NEGATIVAS else valor,
            }
            reg['AvisoDados'] = '; '.join(avisos) or None
            linhas.append(_com_hash(reg))
    return linhas


def linhas_pf(programacoes, repasses):
    """Uma linha por programação financeira (lista TED_PF, ADR 0009 item C); os trf entram somados."""
    por_pf = {}
    for t in repasses:
        por_pf.setdefault(t['id_programacao'], []).append(t)
    linhas = []
    for pf in programacoes:
        trfs = por_pf.get(pf['id_programacao'], [])
        avisos = []
        reg = {
            'Title': str(pf['id_programacao']),
            'IdPlanoAcao': pf['id_plano_acao'],
            'NumeroPF': pf.get('tx_numero_programacao'),
            'Situacao': pf.get('tx_situacao_programacao'),
            'DataRecebimento': _data(pf.get('dh_recebimento_programacao'), 'DataRecebimento', avisos),
            'UGEmitente': pf.get('ug_emitente_programacao'),
            'UGFavorecida': pf.get('ug_favorecida_programacao'),
            'Valor': round(sum(t.get('vl_valor_trf') or 0 for t in trfs), 2) if trfs else None,
            'FontesRecurso': _distintos(t.get('cd_fonte_recurso_trf') for t in trfs),
            'CategoriaGasto': _distintos(t.get('cd_categoria_gasto_trf') for t in trfs),
            'SituacaoContabil': _distintos(t.get('cd_situacao_contabil_trf') for t in trfs),
        }
        reg['AvisoDados'] = '; '.join(avisos) or None
        linhas.append(_com_hash(reg))
    return linhas


VAZIO_FIN = {'ValorPFRecebido': None, 'QtdPF': 0, 'FontesRecurso': None, 'DataUltimaPF': None}
VAZIO_NC = {'QtdNC': 0, 'DataUltimaNC': None}


def resumo_nc(notas_ate_2025, notas):
    """Quantidade e data da última NC ENVIADA por plano, no mesmo critério do PF. Sem valor (ADR 0009, item C)."""
    enviadas = [(n['id_plano_acao'], n['dt_emissao_nota']) for n in notas_ate_2025
                if n['tx_situacao_nota'] == 'ENVIADA']
    enviadas += [(n['id_plano_acao'], n['dt_emissao_nota_nova']) for n in notas
                 if n['tx_situacao_nota_nova'] == 'ENVIADA']
    resumo = {}
    for plano, data in enviadas:
        d = resumo.setdefault(plano, {'QtdNC': 0, 'DataUltimaNC': None})
        d['QtdNC'] += 1
        data = (data or '')[:10]
        if data and data > (d['DataUltimaNC'] or ''):
            d['DataUltimaNC'] = data
    return resumo


def _financeiro(programacoes, repasses):
    """
    PF recebido por plano, segundo o TransfereGov: soma dos repasses (trf) das
    programações financeiras ENVIADAS e as fontes de recurso usadas. É valor de
    referência; em 2026-10-20 bateu com a planilha da COPES em 3 de 5 TEDs.
    """
    enviadas = {pf['id_programacao']: pf for pf in programacoes
                if pf.get('tx_situacao_programacao') == 'ENVIADA'}
    por_plano = {}
    for pf in enviadas.values():
        d = por_plano.setdefault(pf['id_plano_acao'], {'valor': 0.0, 'qtd': 0, 'fontes': set(), 'ultima': ''})
        d['qtd'] += 1
        d['ultima'] = max(d['ultima'], (pf.get('dh_recebimento_programacao') or '')[:10])
    for t in repasses:
        pf = enviadas.get(t['id_programacao'])
        if pf:
            d = por_plano[pf['id_plano_acao']]
            d['valor'] += t.get('vl_valor_trf') or 0
            if t.get('cd_fonte_recurso_trf'):
                d['fontes'].add(t['cd_fonte_recurso_trf'])
    return {plano: {'ValorPFRecebido': round(d['valor'], 2), 'QtdPF': d['qtd'],
                    'FontesRecurso': ', '.join(sorted(d['fontes'])) or None,
                    'DataUltimaPF': d['ultima'] or None}
            for plano, d in por_plano.items()}


if __name__ == '__main__':
    main()
