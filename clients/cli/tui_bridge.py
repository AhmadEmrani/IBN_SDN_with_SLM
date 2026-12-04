"""Presentation transport for the existing synchronous CLI; no HTTP or policy logic.

The worker owns the workflow. Only the Textual event loop owns widgets. Each
prompt accepts exactly one response; navigation never bypasses confirmations.
"""
from contextlib import contextmanager
from dataclasses import dataclass
import json
import re
from rich.json import JSON
from rich.table import Table
from rich.text import Text
from rich.tree import Tree
from clients.cli.console import Terminal


class StopUI(BaseException):
    """Stop a local prompt without turning it into an affirmative answer."""


@dataclass(frozen=True)
class PromptRequest:
    label: str
    default: str | None
    options: tuple[tuple[str, str], ...] = ()

    @property
    def is_menu(self):
        return self.label in ('Select option', 'Twin option')

    @property
    def is_confirmation(self):
        return self.label.endswith(' [y/n]')


def menu_items(lines):
    """Parse the authoritative CLI menus, including labels containing spaces."""
    return [(number, label.strip()) for number, label in
            re.findall(r'(?:^|\n| {2,})(\d+)\s+(.+?)(?= {2,}\d+\s|\n|$)', lines)]


class PromptState:
    def __init__(self):
        self.prompt = None

    def open(self, prompt):
        if self.prompt is not None:
            raise RuntimeError('Overlapping UI prompts')
        self.prompt = prompt

    def take(self, answer, *, menu=False):
        if self.prompt is None or (menu and not self.prompt.is_menu):
            return False, None
        self.prompt = None
        return True, answer


class ConsoleProxy:
    def __init__(self, events):
        self.events = events

    def print(self, *renderables, **kwargs):
        # Preserve native Rich objects, not a pre-rendered ANSI or fixed-width string.
        for item in renderables:
            self.events.put(('output', Text(item) if isinstance(item, str) else item))

    @contextmanager
    def status(self, message, **kwargs):
        self.events.put(('status', str(message)))
        try:
            yield
        finally:
            self.events.put(('status', 'Processing server result…'))


class TextualTerminal(Terminal):
    structured = True

    def __init__(self, events, replies, debug=False):
        self.events, self.replies, self.debug = events, replies, debug
        self.console = ConsoleProxy(events)

    def menu(self, title, lines):
        self.events.put(('menu', (title, tuple(menu_items(lines)))))

    def log(self, level, message):
        colors = {'INFO': '#7dd3fc', 'INPUT': '#67e8f9', 'OK': '#86efac',
                  'SUCCESS': '#4ade80', 'WARN': '#fbbf24', 'ERROR': '#f87171',
                  'DEBUG': '#94a3b8', 'WAIT': '#93c5fd', 'CANCELLED': '#fbbf24'}
        self.events.put(('output', Text.assemble(
            (f'{level:<9} ', 'bold ' + colors.get(level, '#cbd5e1')), str(message))))

    def json(self, data):
        # Rich JSON is rendered by Textual at the current viewport width.
        self.events.put(('output', JSON(json.dumps(data, ensure_ascii=False, default=str),
                                        indent=2, highlight=True)))

    def table(self, title, columns, rows):
        table = Table(title=title, title_style='bold #7dd3fc', header_style='bold #e2e8f0',
                      border_style='#334155', row_styles=['', 'on #152238'],
                      show_lines=False, expand=True)
        for name in columns:
            table.add_column(name, overflow='fold')
        for row in rows:
            table.add_row(*(Text(str(v) if v is not None else '—') for v in row))
        self.events.put(('output', table))

    def topology_map(self, topology):
        """Adjacency visualization from observed links, not a guessed network layout."""
        names = {s['dpid']: s['name'] for s in topology['switches']}
        tree = Tree(Text('Connectivity map — ' + topology['network_id'], style='bold #67e8f9'))
        branches = {s['dpid']: tree.add(Text(f"{s['name']}  ·  DPID {s['dpid']}", style='#93c5fd'))
                    for s in topology['switches']}
        for link in topology['links']:
            for here, other in ((link['a'], link['b']), (link['b'], link['a'])):
                if here['kind'] != 'port':
                    continue
                if other['kind'] == 'host':
                    target = other['host']
                else:
                    target = f"{names.get(other['dpid'], other['dpid'])}:{other['port']}"
                bw = link.get('bandwidth_mbps')
                label = f"port {here['port']} ↔ {target}  |  {bw if bw is not None else 'unshaped'}"
                if bw is not None:
                    label += ' Mbps'
                label += '  |  UP' if link['up'] else '  |  DOWN'
                branches[here['dpid']].add(Text(label, style='#86efac' if link['up'] else '#f87171'))
        self.events.put(('output', tree))

    def select(self, label, options):
        """Native selector; values remain the same numbered CLI responses."""
        return self._ask(PromptRequest(label, None, tuple(options)))

    def input(self, prompt, default=None):
        return self._ask(PromptRequest(prompt, None if default is None else str(default)))

    def _ask(self, request):
        default = request.default
        self.events.put(('prompt', request))
        answer = self.replies.get()
        if answer is StopUI:
            raise StopUI
        if answer is None:
            raise EOFError
        answer = answer.strip()
        return str(default) if not answer and default is not None else answer

    def confirm(self, prompt):
        while True:
            value = self.input(prompt + ' [y/n]', default='n').lower()
            if value in ('y', 'yes'):
                return True
            if value in ('n', 'no'):
                return False
            self.log('WARN', 'Enter y or n. No request has been submitted.')
