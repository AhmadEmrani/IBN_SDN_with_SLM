"""Lazy Textual entry point; ordinary CLI has no UI runtime dependency."""
import sys


def run_tui(run, debug=False):
    if not sys.stdin.isatty() or not sys.stdout.isatty():
        raise SystemExit('TUI needs an interactive terminal; use ./llnet for pipes/scripts.')
    try:
        from clients.cli.textual_app import LLNetApp
    except ModuleNotFoundError as exc:
        if exc.name == 'textual':
            raise SystemExit('Textual is missing. Rebuild the policy-api image, or run ./llnet without --tui.') from None
        raise
    app = LLNetApp(run, debug)
    try:
        app.run()
    finally:
        if app.thread and app.thread.is_alive():
            from clients.cli.tui_bridge import StopUI
            app.replies.put(StopUI)
    if app.failed:
        raise SystemExit(f'LLNet workflow stopped: {app.failed}')
