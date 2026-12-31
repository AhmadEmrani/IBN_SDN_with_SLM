import unittest
from unittest.mock import patch

from clients.cli.textual_app import LLNetApp
from clients.cli.twin import TwinConsole


class ValidationWorkspace(unittest.IsolatedAsyncioTestCase):
    async def test_validation_settings_navigation(self):
        def workflow(term):
            TwinConsole(term).run()

        settings = dict(settings={'incremental': True}, events={}, graph={'classes': 2})
        app = LLNetApp(workflow)
        with patch.object(TwinConsole, 'req', return_value=settings) as req:
            async with app.run_test(size=(125, 50)) as pilot:
                await pilot.pause(0.2)
                self.assertEqual(app.items.get('14'), 'Validation settings')
                app.query_one('#nav-14').scroll_visible(animate=False)
                await pilot.pause(0.15)
                await pilot.click('#nav-14')
                await pilot.pause(0.2)
                req.assert_called_once_with('/validation-settings')
                self.assertIsNone(app.failed)
                await pilot.press('escape')
                await pilot.pause(0.2)
