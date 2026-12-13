#!/usr/bin/env python3
"""Apply ai-stack neo4j init scripts, statement by statement, with raw output."""
import json, re, base64, subprocess

ENV = '/workspace/Projects/ai-stack/.env'
pw = [l.split('=', 1)[1].strip() for l in open(ENV) if l.startswith('NEO4J_PASSWORD=')][0]
auth = base64.b64encode(f'neo4j:{pw}'.encode()).decode()


def q(stmt):
    r = subprocess.run(['curl', '-s', '-m', '60', 'http://neo4j:7474/db/neo4j/tx/commit',
                        '-X', 'POST', '-H', 'Content-Type: application/json',
                        '-H', f'Authorization: Basic {auth}',
                        '-d', json.dumps({'statements': [{'statement': stmt}]})],
                       capture_output=True, text=True)
    return r.stdout


stmts = []
for f in ['/workspace/Projects/ai-stack/neo4j/init/01-schema.cypher',
          '/workspace/Projects/ai-stack/neo4j/init/02-labels.cypher']:
    c = re.sub(r'//.*', '', open(f).read())
    for s in c.split(';'):
        s = s.strip()
        if s:
            stmts.append(s)
print(f'Statement da applicare: {len(stmts)}')

for i, s in enumerate(stmts, 1):
    out = q(s)
    try:
        d = json.loads(out)
        errs = d.get('errors', [])
        res_errs = [e for res in d.get('results', []) for e in res.get('errors', [])]
        ok = not errs and not res_errs
        print(f'[{i:2d}] {"OK " if ok else "ERR"} {s.splitlines()[0][:70]}')
        if not ok:
            print('     ', json.dumps(errs or res_errs)[:400])
    except Exception as e:
        print(f'[{i:2d}] RAW {out[:300]}')

print('--- VERIFICA ---')
print('CONSTRAINTS:', q('SHOW CONSTRAINTS YIELD name RETURN name ORDER BY name')[:200])
print('INDEXES:', q('SHOW INDEXES YIELD name RETURN name ORDER BY name')[:200])
