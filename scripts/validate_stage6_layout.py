#!/usr/bin/env python3
"""Dependency/layout checks; standard library only; no imports of runtime modules."""
import argparse
import ast
from pathlib import Path
import re
import shlex
import sys


def validate(root):
    backend=root/'backend'; app=backend/'app'
    assert backend.is_dir() and not (root/'policy-manager').exists(), 'old backend present or new backend missing'
    assert not any((root/p).exists() for p in ['docker-compose.yml','compose.stage5c.yml','compose.stage5d.yml']), 'obsolete Compose file'
    modules={}
    for p in backend.rglob('*.py'):
        rel=p.relative_to(backend).as_posix()[:-3].replace('/','.')
        if rel.endswith('.__init__'): rel=rel[:-9]
        modules[rel]=p
        ast.parse(p.read_text(), filename=str(p))
    expected=['app.policy.main','app.policy.cli.dispatch_outbox','app.policy.cli.observe_flows','app.intents.orchestrator.main','app.intents.retrieval.main','app.capabilities.firewall.compiler','app.capabilities.firewall.preview','app.capabilities.registry','app.paths']
    for m in expected: assert m in modules, 'missing module '+m
    errors=[];graph={}
    def internal_imports(p):
        tree=ast.parse(p.read_text(),filename=str(p)); refs=set()
        for n in ast.walk(tree):
            if isinstance(n,ast.Import):
                refs.update(a.name for a in n.names if a.name.split('.')[0] in ('app','tests'))
            elif isinstance(n,ast.ImportFrom) and not n.level and n.module and n.module.split('.')[0] in ('app','tests'):
                refs.add(n.module)
                refs.update(n.module+'.'+a.name for a in n.names if n.module+'.'+a.name in modules)
            elif isinstance(n,ast.ImportFrom) and n.level and p.is_relative_to(app):
                # Resolve relative imports based on the file's package.
                pack=list(p.relative_to(backend).parts[:-1]); parts=pack[:len(pack)-n.level+1]
                name='.'.join(parts+([n.module] if n.module else []));refs.add(name)
                refs.update(name+'.'+a.name for a in n.names if name+'.'+a.name in modules)
        return refs
    for m,p in modules.items():
        refs=internal_imports(p);graph[m]=refs
        for ref in refs:
            if ref not in modules: errors.append(f'{m}: missing {ref}')
            if m.startswith(('app.intents','app.capabilities')) and not (ref=='app' or ref=='app.paths' or ref.startswith(('app.intents','app.capabilities'))):
                errors.append(f'{m}: read-only boundary violation {ref}')
        if m.startswith(('app.intents','app.capabilities')) and re.search(r'Path\(__file__\)\.resolve\(\)\.parents\[3\]',p.read_text()):
            errors.append(f'{m}: old root resolution')
    for p in (root/'scripts').glob('*.py'):
        for ref in internal_imports(p):
            if ref not in modules: errors.append(f'{p.name}: missing {ref}')
    # Derive image module inventories from actual COPY source lines. Verify import closure
    # of service entrypoints and all test modules assigned to the corresponding image.
    for image,entry,groups in [
        ('policy-api',['app.policy.main','app.policy.cli.dispatch_outbox','app.policy.cli.observe_flows'],['policy']),
        ('intent-api',['app.intents.orchestrator.main'],['intents','capabilities','architecture']),
        ('retriever',['app.intents.retrieval.main'],['retrieval'])]:
        df=root/f'infra/docker/{image}/Dockerfile';available=set()
        for line in df.read_text().splitlines():
            if not line.startswith('COPY '):continue
            for src in shlex.split(line)[1:-1]:
                q=root/src
                if not q.exists(): errors.append(f'{image}: missing COPY source {src}');continue
                for m,p in modules.items():
                    if p==q or p.is_relative_to(q):available.add(m)
        if image!='policy-api':
            for m in available:
                if m.startswith(('app.policy','app.infrastructure')) or m=='app.config':errors.append(f'{image}: actionable module copied: {m}')
        queue=entry+[m for m in modules if any(m.startswith('tests.'+g+'.test_') for g in groups)]
        seen=set()
        while queue:
            m=queue.pop()
            if m in seen:continue
            seen.add(m)
            if m not in available: errors.append(f'{image}: import closure missing COPY for {m}');continue
            queue.extend(graph.get(m,()))
            # Python executes parent package __init__ files on import.
            queue.extend('.'.join(m.split('.')[:i]) for i in range(1,len(m.split('.'))) if '.'.join(m.split('.')[:i]) in modules)
        print(f'PASS inventory: {image}: {len(available)} modules copied, {len(seen)} reachable modules checked')
    for p in [root/'compose.yaml',*(root/'infra/docker').glob('*/Dockerfile')]:
        if 'policy-manager/' in p.read_text() or 'app.cli.' in p.read_text():errors.append(f'{p.name}: stale runtime path')
    ini=(backend/'alembic.ini').read_text();assert '%(here)s/migrations' in ini
    versions=sorted(p.name for p in (backend/'migrations/versions').glob('*.py'))
    assert len(versions)==5 and '0004_resource_lifecycle.py' in versions and '0005_intent_workflow.py' in versions, 'unexpected migration layout'
    assert (app/'static/swagger-ui-bundle.js').is_file() and (app/'static/swagger-ui.css').is_file()
    if errors: raise AssertionError('\n'.join(errors))
    print(f'PASS static: {len(modules)} Python modules parsed, import graph, Docker COPY closure, preview isolation, migration layout')

if __name__=='__main__':
    a=argparse.ArgumentParser();a.add_argument('--root',type=Path,default=Path(__file__).resolve().parents[1]);args=a.parse_args()
    try:validate(args.root.resolve())
    except (AssertionError,SyntaxError,OSError,ValueError) as e:print('FAIL static:',e,file=sys.stderr);sys.exit(1)
