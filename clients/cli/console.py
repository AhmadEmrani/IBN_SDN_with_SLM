"""Terminal presentation. Rich is installed in the existing policy image."""
from rich.console import Console
from rich.table import Table
from rich.panel import Panel
from rich.text import Text
from rich.prompt import Prompt, Confirm
import json

COLORS = {'INFO': 'cyan', 'INPUT': 'magenta', 'OK': 'green', 'SUCCESS': 'bold green',
          'WARN': 'yellow', 'ERROR': 'bold red', 'DEBUG': 'dim', 'WAIT': 'blue', 'CANCELLED': 'yellow'}


class Terminal:
    def __init__(self, debug=False):
        self.console = Console()
        self.debug = debug

    def log(self, level, message):
        self.console.print(Text.assemble((f'[{level:<9}] ', COLORS.get(level, 'white')), str(message)))

    def input(self, prompt, default=None):
        return Prompt.ask(Text.assemble(('[INPUT] ', 'magenta'), prompt), default=default, console=self.console)

    def confirm(self, prompt):
        return Confirm.ask(Text.assemble(('[INPUT] ', 'magenta'), prompt), default=False, console=self.console)

    def json(self, data):
        self.console.print_json(json.dumps(data, ensure_ascii=False, default=str))

    def table(self, title, columns, rows):
        table = Table(title=title, show_lines=False)
        for name in columns:
            table.add_column(name)
        for row in rows:
            table.add_row(*(Text(str(v) if v is not None else '-') for v in row))
        self.console.print(table)

    def menu(self, title, lines):
        self.console.print(lines)

    def banner(self):
        self.console.print(Panel('LLNet | Intent-Based Networking\nSLM · SDN · Digital Twin-ready', border_style='cyan'))
        self.log('WARN', 'Isolated lab: Twin is available for separate experiments only. Mandatory safety validation and full automation are not enabled (Stage 8).')
