#!/usr/bin/env python3
"""Grava itens (labels) num calendário do Big Ass Calendar direto no Firestore.

Por que existe: o app salva o documento INTEIRO (set sem merge). Quem grava por
fora precisa mexer SÓ no campo `labels` e com a trava de versão (updateTime),
senão apaga o calendário ou atropela uma edição feita no app no mesmo minuto.

Uso (python3 puro, sem dependências; precisa do gcloud logado numa conta dona
do projeto oc-big-ass-calendar, ex.: bim.oficina@gmail.com):

  python3 ferramentas/calendario.py calendarios
  python3 ferramentas/calendario.py listar  --cal Jessica
  python3 ferramentas/calendario.py adicionar --cal Jessica --texto "Reunião com o gestor" \
          --cat finance --inicio 2027-02-05 [--fim 2027-02-06]
  python3 ferramentas/calendario.py importar --cal Lançamentos itens.json
  python3 ferramentas/calendario.py remover --cal Jessica --id abc123xyz0

`--dry-run` em qualquer comando de escrita mostra o que mudaria sem gravar.
Backup do documento inteiro antes de cada escrita em ~/.bac-backups/.
"""
import argparse
import datetime
import json
import os
import random
import string
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

PROJECT = 'oc-big-ass-calendar'
EMAIL_PADRAO = 'bim.oficina@gmail.com'
BASE = f'https://firestore.googleapis.com/v1/projects/{PROJECT}/databases/(default)/documents'
BACKUP_DIR = os.path.expanduser('~/.bac-backups')

# Tem que bater com CATEGORIES do app.js (a cor é forçada pela categoria ao carregar)
CATEGORIAS = {
    'adventure': '#0094D6',  # azul
    'marriage':  '#EC407A',  # rosa
    'health':    '#7CB342',  # verde
    'kids':      '#9791F1',  # roxo
    'business':  '#FF612E',  # laranja
    'personal':  '#FDD835',  # amarelo
    'family':    '#E53935',  # vermelho
    'finance':   '#00BCD4',  # ciano
}


def token(conta):
    cmd = ['gcloud', 'auth', 'print-access-token']
    if conta:
        cmd.append('--account=' + conta)
    return subprocess.check_output(cmd, text=True).strip()


def req(metodo, url, tok, corpo=None, projeto_cota=False):
    dados = json.dumps(corpo).encode() if corpo is not None else None
    r = urllib.request.Request(url, data=dados, method=metodo)
    r.add_header('Authorization', 'Bearer ' + tok)
    r.add_header('Content-Type', 'application/json')
    if projeto_cota:
        r.add_header('x-goog-user-project', PROJECT)
    try:
        with urllib.request.urlopen(r) as resp:
            return json.load(resp)
    except urllib.error.HTTPError as e:
        msg = e.read().decode()
        if e.code in (409, 400) and 'FAILED_PRECONDITION' in msg:
            sys.exit('Alguém salvou este calendário agora há pouco (no app ou outro Claude). '
                     'Nada foi gravado. Rode o comando de novo.')
        sys.exit(f'Erro {e.code} do Firebase: {msg[:400]}')


def uid_do_email(tok, email):
    d = req('POST', f'https://identitytoolkit.googleapis.com/v1/projects/{PROJECT}/accounts:lookup',
            tok, {'email': [email]}, projeto_cota=True)
    users = d.get('users') or []
    if not users:
        sys.exit(f'Nenhum login do calendário com o e-mail {email}')
    return users[0]['localId']


def valor(v):
    """Firestore REST -> Python."""
    if 'stringValue' in v: return v['stringValue']
    if 'integerValue' in v: return int(v['integerValue'])
    if 'booleanValue' in v: return v['booleanValue']
    if 'doubleValue' in v: return v['doubleValue']
    if 'nullValue' in v: return None
    if 'arrayValue' in v: return [valor(x) for x in v['arrayValue'].get('values', [])]
    if 'mapValue' in v: return {k: valor(x) for k, x in v['mapValue'].get('fields', {}).items()}
    return v


def label_rest(l):
    return {'mapValue': {'fields': {k: {'stringValue': str(l[k])} for k in
            ('id', 'text', 'color', 'category', 'startDate', 'endDate')}}}


class Ctx:
    def __init__(self, a):
        self.tok = token(a.conta)
        self.uid = uid_do_email(self.tok, a.email)
        self.user_url = f'{BASE}/users/{self.uid}'

    def calendarios(self):
        d = req('GET', self.user_url, self.tok)
        return valor(d['fields']['calendars']) if 'calendars' in d.get('fields', {}) else []

    def achar(self, nome):
        cals = self.calendarios()
        alvo = nome.strip().lower()
        achados = [c for c in cals if c['id'] == nome or alvo in c.get('label', '').lower()]
        if len(achados) != 1:
            nomes = ', '.join(f"{c.get('label')} ({c['id']})" for c in cals)
            sys.exit(f'Calendário "{nome}" não identificado. Existem: {nomes}')
        return achados[0]

    def ler(self, cal_id):
        d = req('GET', f'{self.user_url}/calendars/{cal_id}', self.tok)
        return d


def novo_id():
    return ''.join(random.choice(string.ascii_lowercase + string.digits) for _ in range(10))


def validar(item, ano):
    cat = item.get('category')
    if cat not in CATEGORIAS:
        sys.exit(f'Categoria "{cat}" inválida. Use: {", ".join(CATEGORIAS)}')
    ini = item['startDate']; fim = item.get('endDate') or ini
    for d in (ini, fim):
        try:
            dt = datetime.date.fromisoformat(d)
        except ValueError:
            sys.exit(f'Data "{d}" inválida (formato AAAA-MM-DD)')
        if ano and dt.year != ano:
            sys.exit(f'{d} está fora do ano do calendário ({ano}): o app não mostraria')
    if fim < ini:
        sys.exit(f'Fim {fim} antes do início {ini}')
    if not item.get('text', '').strip():
        sys.exit('Item sem texto')
    return {'id': item.get('id') or novo_id(), 'text': item['text'].strip(),
            'color': CATEGORIAS[cat], 'category': cat, 'startDate': ini, 'endDate': fim}


def gravar(ctx, cal, doc, labels, dry):
    cal_id = cal['id']
    antes = len(valor(doc['fields'].get('labels', {'arrayValue': {}})))
    print(f"{cal.get('label')}: {antes} itens -> {len(labels)} itens")
    if dry:
        print('(dry-run: nada gravado)')
        return
    os.makedirs(BACKUP_DIR, exist_ok=True)
    carimbo = datetime.datetime.now().strftime('%Y%m%d-%H%M%S')
    bk = os.path.join(BACKUP_DIR, f'{cal_id}_{carimbo}.json')
    with open(bk, 'w') as f:
        json.dump(doc, f, ensure_ascii=False)
    q = urllib.parse.urlencode({'updateMask.fieldPaths': 'labels',
                                'currentDocument.updateTime': doc['updateTime']})
    corpo = {'fields': {'labels': {'arrayValue': {'values': [label_rest(l) for l in labels]}}}}
    req('PATCH', f"{ctx.user_url}/calendars/{cal_id}?{q}", ctx.tok, corpo)
    conferido = valor(ctx.ler(cal_id)['fields'].get('labels', {'arrayValue': {}}))
    if len(conferido) != len(labels):
        sys.exit(f'ATENÇÃO: gravei {len(labels)} mas a nuvem tem {len(conferido)}. Backup: {bk}')
    print(f'Gravado e conferido. Backup do antes: {bk}')


def main():
    p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument('--email', default=EMAIL_PADRAO, help='login do app dono dos calendários')
    p.add_argument('--conta', default=os.environ.get('BAC_GCLOUD_ACCOUNT'),
                   help='conta do gcloud (padrão: a ativa)')
    sub = p.add_subparsers(dest='cmd', required=True)
    sub.add_parser('calendarios')
    s = sub.add_parser('listar'); s.add_argument('--cal', required=True)
    s = sub.add_parser('adicionar')
    for k in ('--cal', '--texto', '--cat', '--inicio'):
        s.add_argument(k, required=True)
    s.add_argument('--fim'); s.add_argument('--dry-run', action='store_true')
    s = sub.add_parser('importar'); s.add_argument('--cal', required=True); s.add_argument('arquivo')
    s.add_argument('--dry-run', action='store_true')
    s = sub.add_parser('remover'); s.add_argument('--cal', required=True)
    s.add_argument('--id', required=True, action='append'); s.add_argument('--dry-run', action='store_true')
    a = p.parse_args()

    ctx = Ctx(a)
    if a.cmd == 'calendarios':
        for c in ctx.calendarios():
            print(f"{c.get('emoji', '')} {c.get('label')}  ({c['id']})")
        return

    cal = ctx.achar(a.cal)
    doc = ctx.ler(cal['id'])
    campos = doc.get('fields', {})
    ano = valor(campos.get('settings', {'mapValue': {}})).get('year')
    labels = valor(campos.get('labels', {'arrayValue': {}}))

    if a.cmd == 'listar':
        print(f"{cal.get('label')} · ano {ano} · {len(labels)} itens")
        for l in sorted(labels, key=lambda x: (x['startDate'], x['endDate'])):
            per = l['startDate'] if l['startDate'] == l['endDate'] else f"{l['startDate']} a {l['endDate']}"
            print(f"  {per:<24} {l['category']:<9} {l['text']}  [{l['id']}]")
        return

    if a.cmd == 'adicionar':
        novos = [validar({'text': a.texto, 'category': a.cat, 'startDate': a.inicio,
                          'endDate': a.fim}, ano)]
    elif a.cmd == 'importar':
        with open(a.arquivo) as f:
            brutos = json.load(f)
        # aceita {text,category,startDate,endDate} ou {texto,cat,inicio,fim}
        novos = [validar({'text': b.get('text') or b.get('texto'),
                          'category': b.get('category') or b.get('cat'),
                          'startDate': b.get('startDate') or b.get('inicio'),
                          'endDate': b.get('endDate') or b.get('fim')}, ano) for b in brutos]
    if a.cmd in ('adicionar', 'importar'):
        chaves = {(l['text'], l['startDate'], l['endDate']) for l in labels}
        repetidos = [n for n in novos if (n['text'], n['startDate'], n['endDate']) in chaves]
        for r in repetidos:
            print(f"  já existe, pulei: {r['startDate']} {r['text']}")
        novos = [n for n in novos if n not in repetidos]
        for n in novos:
            print(f"  + {n['startDate']}..{n['endDate']} {n['category']} {n['text']}")
        if not novos:
            print('Nada novo para gravar.')
            return
        gravar(ctx, cal, doc, labels + novos, a.dry_run)
    elif a.cmd == 'remover':
        ids = set(a.id)
        faltando = ids - {l['id'] for l in labels}
        if faltando:
            sys.exit(f'IDs não encontrados: {", ".join(faltando)} (use listar)')
        for l in labels:
            if l['id'] in ids:
                print(f"  - {l['startDate']} {l['text']}")
        gravar(ctx, cal, doc, [l for l in labels if l['id'] not in ids], a.dry_run)


if __name__ == '__main__':
    main()
