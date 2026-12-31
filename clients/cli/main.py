"""Persistent interactive console. Server events are displayed, never fabricated."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import json
import time
from uuid import uuid4
from clients.cli.api_client import API, APIError
from clients.cli.console import Terminal
from clients.cli.twin import TwinConsole
from clients.cli.validation import render

TERMINAL = {'succeeded', 'failed', 'rejected', 'unresolved', 'blocked', 'cancelled', 'needs_clarification', 'unsupported'}


class ConsoleApp:
    def __init__(self, api, terminal, network='diamond', mode='human_approval'):
        self.api, self.term, self.network, self.mode = api, terminal, network, mode
        self.seen = set()

    def events(self, intent_id):
        for event in self.api.workflow(intent_id, '/events'):
            if event['id'] in self.seen:
                continue
            self.seen.add(event['id'])
            details = event['details']
            if event['code']=='safety.validation_result':
                render(self.term,details)
                continue
            if self.term.debug:
                msg = json.dumps(details, ensure_ascii=False, default=str)
            else:
                msg = ' '.join(f'{k}={v}' for k, v in details.items() if k not in ('routing', 'candidate_hash'))
            self.term.log(event['level'], event['code'] + (': ' + msg if msg else ''))

    def report(self, state):
        status = state['status']
        if status == 'succeeded':
            self.term.log('SUCCESS', f"Verified deployment: {state['policy_id']} (operation {state['operation_id']})")
        elif status in ('failed', 'rejected', 'unresolved', 'blocked'):
            self.term.log('ERROR', f"{status}: {state.get('error_code')} {state.get('error_message') or ''}")
        else:
            self.term.log('INFO', f"{status}: {state.get('clarification') or state.get('reason_code') or ''}")
        if state.get('airflow_run_id'):
            self.term.log('INFO', 'Airflow: ' + state['airflow_run_id'])

    def prepare(self, intent_id):
        # The prepare request is synchronous, but status and durable events can be
        # observed concurrently through the existing REST API. No fake stage timers.
        self.term.log('WAIT', 'BGE routing, few-shot retrieval and Phi generation in progress...')
        pool = ThreadPoolExecutor(max_workers=1)
        future = pool.submit(self.api.workflow, intent_id, '/prepare', 'POST', None, 1000)
        try:
            with self.term.console.status('Waiting for real Intent API response...', spinner='dots'):
                while not future.done():
                    try:
                        self.events(intent_id)
                    except APIError:
                        pass
                    time.sleep(1)
            result = future.result()
            self.events(intent_id)
            return result
        finally:
            pool.shutdown(wait=False, cancel_futures=True)

    def track(self, intent_id, timeout=1800):
        end = time.monotonic() + timeout
        last = None
        while time.monotonic() < end:
            self.events(intent_id)
            row = self.api.workflow(intent_id)
            if row['status'] != last:
                self.term.log('INFO', 'Status: ' + row['status'])
                last = row['status']
            if row['status'] in TERMINAL:
                self.report(row)
                return row
            if row['status'] == 'awaiting_approval':
                return row
            time.sleep(2)
        self.term.log('WARN', 'Polling timed out; server operation may still be running. Resume via intent ID: ' + intent_id)
        return self.api.workflow(intent_id)

    def review(self, row):
        intent_id = row['intent_id']
        if row['status'] in ('received', 'generating', 'validating'):
            row = self.prepare(intent_id)
            if row['status'] in ('generating','validating'):
                self.term.log('WARN', f"Generation already in progress; retry after {row.get('generation_retry_at')}")
                return
        if row.get('candidate_id'):
            c = self.api.workflow(intent_id, '/candidate')
            definition = c['definition']
            self.term.table('Candidate', ['Field', 'Value'], [('Intent ID', intent_id), ('Type', definition['policy']['type']),
                            ('Network', definition['scope']['network_id']), ('DPIDs', ', '.join(definition['scope']['switches'])),
                            ('Hash', c['candidate_hash'])])
            # Full normalized definition is exactly what the operator approves.
            self.term.json(definition)
            validation=c['preview'].get('validation') or {}
            if validation:render(self.term,validation)
            if self.term.debug:
                self.term.json(c['preview'])
            if row['status'] == 'awaiting_approval':
                if validation.get('decision') not in ('PASS','READY_FOR_REVIEW'):
                    self.term.log('ERROR','Approval unavailable for this validation result.')
                    return
                self.term.log('INFO', 'Approval covers the displayed definition. Execution may still be refused.')
                action = self.term.input('Approve / reject / leave pending [a/r/l]', default='l').lower()
                if action in ('a', 'r'):
                    row = self.api.workflow(intent_id, '/approve' if action == 'a' else '/reject', 'POST',
                                            {'candidate_hash': c['candidate_hash']})
                else:
                    self.term.log('INFO', 'Candidate saved. Resume using intent ID: ' + intent_id)
                    return
        self.events(intent_id)
        if row.get('operation_id') and row['status'] not in TERMINAL:
            self.track(intent_id)
        else:
            self.report(row)

    def submit_intent(self):
        text = self.term.input('Enter network intent')
        if not text.strip():
            return
        row = self.api.create(text, self.network, self.mode)
        self.term.log('OK', 'Intent registered: ' + row['intent_id'])
        self.review(row)

    def list_intents(self):
        rows = self.api.request('/api/v1/workflows/intents')
        self.term.table('Recent intents', ['Intent ID', 'Status', 'Capability', 'Text'],
                        [(r['intent_id'], r['status'], r['capability'], r['text'][:70]) for r in rows])

    def list_policies(self):
        rows = self.api.request('/api/v1/policies')
        self.term.table('Policies', ['Policy ID', 'Type', 'Desired', 'Applied', 'Revision'],
                        [(r['id'], r['definition']['policy']['type'], r['desired_state'], r['applied_state'], r['revision']) for r in rows])

    def policy_command(self, kind):
        pid = self.term.input('Policy ID')
        path = '/api/v1/policies/' + pid
        if kind == 'inspect':
            self.term.json(self.api.request(path + '/status'))
            self.term.json(self.api.request(path))
            return
        if self.mode != 'human_approval':
            self.term.log('ERROR', 'Direct operator commands are only available in Human Approval mode.')
            return
        body, revision = None, None
        method = 'DELETE' if kind == 'delete' else 'PATCH' if kind == 'update' else 'POST'
        if kind == 'update':
            current = self.api.request(path)
            revision = current['revision']
            self.term.json(current['definition'])
            body = json.loads(self.term.input('Paste complete revised Policy JSON (one line)'))
            self.term.json(body)
        elif kind in ('enable', 'disable'):
            path += '/' + kind
        if not self.term.confirm(f'{kind} {pid} using the Policy API?'):
            self.term.log('CANCELLED', 'No request submitted.')
            return
        accepted = self.api.request(path, method, body, key=uuid4().hex, revision=revision)
        self.term.log('OK', 'Operation accepted: ' + accepted['operation_id'])
        self.track_operation(accepted['operation_id'])

    def track_operation(self, opid=None):
        opid = opid or self.term.input('Operation ID')
        end = time.monotonic() + 1800
        last = None
        while time.monotonic() < end:
            op = self.api.request('/api/v1/operations/' + opid)
            if op['status'] != last:
                last = op['status']
                self.term.log('INFO', f"{opid}: {last}")
            for event in self.api.request('/api/v1/operations/' + opid + '/events'):
                if event['id'] in self.seen:
                    continue
                self.seen.add(event['id'])
                if event['event_type']=='safety.validation_result':
                    render(self.term,event['details'])
                elif event['event_type'].startswith('safety.'):
                    self.term.log('INFO',event['event_type']+': '+str(event['details']))
            if last in TERMINAL:
                self.term.json(op)
                return
            time.sleep(2)
        self.term.log('WARN', 'Polling timed out; resume via operation ID: ' + opid)

    def network_status(self):
        status = self.api.request('/api/v1/workflows/status')
        for name, result in status.get('services', {}).items():
            level = 'OK' if result in ('online', 'health_endpoint_ok') else 'WARN' if result != 'unavailable' else 'ERROR'
            self.term.log(level, f'{name}: {result}')
        self.term.log('INFO', f"Connected DPIDs: {status['switches']} | Safety: {status['safety_mode']}")

    def settings(self):
        network = self.term.input('Network [diamond/lab]', default=self.network)
        mode = self.term.input('Mode [human_approval/full_automation]', default=self.mode)
        if network not in ('diamond', 'lab') or mode not in ('human_approval', 'full_automation'):
            self.term.log('ERROR', 'Invalid network or mode.')
            return
        self.network, self.mode = network, mode

    def run(self):
        self.term.banner()
        try:
            self.network_status()
        except APIError as exc:
            self.term.log('WARN', str(exc))
        actions = {'1': self.submit_intent, '2': self.list_intents,
                   '3': lambda: self.review(self.api.workflow(self.term.input('Intent ID'))),
                   '4': self.list_policies, '5': lambda: self.policy_command('inspect'),
                   '6': lambda: self.policy_command('update'), '7': lambda: self.policy_command('enable'),
                   '8': lambda: self.policy_command('disable'), '9': lambda: self.policy_command('delete'),
                   '10': self.track_operation, '11': self.network_status, '12': self.settings,
                   '13': lambda: TwinConsole(self.term).run()}
        while True:
            self.term.log('INFO', f'Network: {self.network} | Mode: {self.mode}')
            self.term.menu(f'LLNet | {self.network} | {self.mode}', '1 Submit intent   2 Recent intents   3 Resume intent\n4 List policies   5 Inspect policy   6 Update policy\n7 Enable policy   8 Disable policy   9 Delete policy\n10 Track operation   11 Network status   12 Settings   13 Digital Twin   0 Exit')
            try:
                choice = self.term.input('Select option', default='1')
                if choice == '0':
                    return
                if choice in actions:
                    actions[choice]()
                else:
                    self.term.log('ERROR', 'Unknown option.')
            except (KeyboardInterrupt, EOFError):
                self.term.log('WARN', 'Console interrupted. Server operations are not cancelled; use resume/track.')
                return
            except (APIError, ValueError, KeyError, TypeError) as exc:
                self.term.log('ERROR', str(exc))


def main():
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument('--debug', action='store_true')
    p.add_argument('--tui', action='store_true', help='Fixed header, scrollable output and fixed input')
    p.add_argument('--twin', action='store_true', help='Open Twin console directly')
    p.add_argument('--network', choices=('diamond', 'lab'), default='diamond')
    p.add_argument('--mode', choices=('human_approval', 'full_automation'), default='human_approval')
    p.add_argument('--client-id', default='local-lab')
    args = p.parse_args()
    def run(term):
        if args.twin:
            TwinConsole(term).run()
        else:
            ConsoleApp(API(requester=args.client_id), term, args.network, args.mode).run()
    if args.tui:
        from clients.cli.tui import run_tui
        run_tui(run, args.debug)
    else:
        run(Terminal(args.debug))


if __name__ == '__main__':
    main()
