"""
Falha (e o GitHub avisa por e-mail) quando os dados de TED estão velhos.

Lê dados/status.json, gravado por coleta_ted.py. Roda depois do commit, mesmo quando a
coleta falha, para o aviso não impedir a gravação dos dados.
"""

import datetime
import json
import os
import sys

STATUS = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', 'dados', 'status.json')
DIAS_FONTE = 3      # a API informa atualização diária
DIAS_MUDANCA = 15   # há mudança em TED, NC ou PF quase todo dia; a folga cobre o recesso


def problemas(status, hoje):
    def dias(campo):
        return (hoje - datetime.date.fromisoformat(status[campo][:10])).days

    lista = []
    if dias('data_fonte') > DIAS_FONTE:
        lista.append(f"Última coleta com dados da fonte: {status['data_fonte'][:10]}, há {dias('data_fonte')} dias.")
    if dias('ultima_mudanca') > DIAS_MUDANCA:
        lista.append(f"Nenhum TED, NC ou PF mudou desde {status['ultima_mudanca']}, há {dias('ultima_mudanca')} dias. "
                     'A API pode ter parado de receber dados.')
    return lista


if __name__ == '__main__':
    with open(STATUS, encoding='utf-8') as f:
        encontrados = problemas(json.load(f), datetime.datetime.now(datetime.timezone.utc).date())
    for p in encontrados:
        print(f'::error title=Dados de TED parados::{p}')
    sys.exit(1 if encontrados else 0)
