import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

os.environ.setdefault('QT_QPA_PLATFORM', 'offscreen')

from PySide6.QtCore import QSettings
from PySide6.QtWidgets import QApplication

from app.catalog import ClientCatalog, default_translator


class CatalogDefaultTests(unittest.TestCase):
    def test_backend_default_can_change_without_removing_gemini(self):
        catalog = ClientCatalog.fallback()
        catalog['translators'].append({'id': 'GPT-6-Luna', 'label': 'GPT Luna', 'credits': 1})
        catalog['default_translator'] = 'GPT-6-Luna'
        self.assertTrue(ClientCatalog._is_valid(catalog))
        self.assertEqual(default_translator(catalog), 'GPT-6-Luna')
        self.assertIn('Gemini-3.1-Flash-Lite', [item['id'] for item in catalog['translators']])

    def test_old_and_malformed_defaults_use_an_available_fallback(self):
        catalog = ClientCatalog.fallback()
        for value in (None, '', 'retired-model', {}, ['GPT-6-Luna']):
            with self.subTest(value=value):
                catalog['default_translator'] = value
                self.assertEqual(default_translator(catalog), 'Gemini-3.1-Flash-Lite')
        del catalog['default_translator']
        self.assertEqual(default_translator(catalog), 'Gemini-3.1-Flash-Lite')
        catalog['translators'] = [{'id': 'GPT-6-Luna'}]
        self.assertEqual(default_translator(catalog), 'GPT-6-Luna')
        catalog['translators'] = []
        self.assertEqual(default_translator(catalog), '')


class SettingsDefaultTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        from app.ui.settings.settings_page import SettingsPage
        cls.page_class = SettingsPage
        cls.application = QApplication.instance() or QApplication([])

    def setUp(self):
        self.directory = tempfile.TemporaryDirectory(dir=Path(__file__).parent)
        self.addCleanup(self.directory.cleanup)
        self.settings = QSettings(os.path.join(self.directory.name, 'settings.ini'), QSettings.IniFormat)
        self.addCleanup(self.settings.sync)
        self.catalog = ClientCatalog.fallback()
        self.catalog['translators'].append({'id': 'GPT-6-Luna', 'label': 'GPT Luna', 'credits': 1})
        self.catalog['default_translator'] = 'GPT-6-Luna'
        for patcher in (
            patch('app.ui.settings.settings_page.QSettings', return_value=self.settings),
            patch('app.ui.settings.settings_page.AuthClient'),
            patch.object(self.page_class, '_refresh_credits_on_startup'),
            patch.object(ClientCatalog, 'load', return_value=self.catalog),
            patch.object(ClientCatalog, 'refresh_async'),
        ):
            patcher.start()
            self.addCleanup(patcher.stop)

    def make_page(self):
        page = self.page_class()
        self.addCleanup(page.close)
        page.load_settings()
        return page

    def test_fresh_install_and_automatic_save_keep_following_default(self):
        page = self.make_page()
        self.assertEqual(page.get_tool_selection('translator'), 'GPT-6-Luna')
        page.save_settings()
        self.assertTrue(self.settings.value('tools/translator_uses_default', type=bool))
        fresh = {**self.catalog, 'default_translator': 'Gemini-3.1-Flash-Lite'}
        page._apply_remote_catalog(fresh)
        self.assertEqual(page.get_tool_selection('translator'), 'Gemini-3.1-Flash-Lite')
        page.load_settings()
        self.assertEqual(page.get_tool_selection('translator'), 'Gemini-3.1-Flash-Lite')

    def test_legacy_gemini_follows_backend_default_and_keeps_following_after_save(self):
        self.settings.setValue('tools/translator', 'Gemini-3.1-Flash-Lite')
        page = self.make_page()
        self.assertEqual(page.get_tool_selection('translator'), 'GPT-6-Luna')
        self.assertTrue(page._translator_uses_default)
        page.save_settings()
        self.assertTrue(self.settings.value('tools/translator_uses_default', type=bool))
        reloaded = self.make_page()
        reloaded._apply_remote_catalog({**self.catalog, 'default_translator': 'Gemini-3.1-Flash-Lite'})
        self.assertEqual(reloaded.get_tool_selection('translator'), 'Gemini-3.1-Flash-Lite')

    def test_legacy_other_choice_survives_backend_default(self):
        self.settings.setValue('tools/translator', 'GPT-4.1')
        page = self.make_page()
        self.assertEqual(page.get_tool_selection('translator'), 'GPT-4.1')
        self.assertFalse(page._translator_uses_default)
        page._apply_remote_catalog(self.catalog)
        self.assertEqual(page.get_tool_selection('translator'), 'GPT-4.1')

    def test_manual_choice_survives_refresh_save_and_reload(self):
        page = self.make_page()
        combo = page.ui.translator_combo
        index = combo.findData('Gemini-3.1-Flash-Lite')
        combo.setCurrentIndex(index)
        combo.activated.emit(index)
        page._apply_remote_catalog(self.catalog)
        self.assertEqual(page.get_tool_selection('translator'), 'Gemini-3.1-Flash-Lite')
        page.save_settings()
        self.assertFalse(self.settings.value('tools/translator_uses_default', type=bool))
        reloaded = self.make_page()
        self.assertEqual(reloaded.get_tool_selection('translator'), 'Gemini-3.1-Flash-Lite')


if __name__ == '__main__':
    unittest.main()
