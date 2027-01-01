import ast
import hashlib
import importlib.util
import math
import re
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from pathlib import Path
from types import SimpleNamespace

SOURCE = Path(__file__).resolve().parents[1] / 'packaging/ubuntu/snapshot/workbench/server.py'

class RunningAccounts(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        spec = importlib.util.spec_from_file_location('inventory', SOURCE.with_name('shared_session_controller.py'))
        cls.inventory = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(cls.inventory)

    def setUp(self):
        self.real = dict(profile='account-user', state='verified', email='fixture@example.invalid')
        self.export = dict(profile='music-export', state='attention')
        self.flags = ['chrome', '--remote-debugging-port=9301', '--user-data-dir=/profiles/account-user']
        self.music = ['chrome', '--remote-debugging-port=9301', '--user-data-dir=/profiles/music-export']

    def inventory_for(self, rows, processes):
        chrome = SimpleNamespace(debug_port=lambda name: 9301)
        paths = SimpleNamespace(profile_dir=lambda name: '/profiles/' + name)
        entries = [Path('/proc') / str(pid) / 'cmdline' for pid in range(len(processes))]
        with patch.object(Path, 'glob', return_value=entries), patch.object(
                self.inventory, 'process_args', side_effect=lambda pid: processes[int(pid)]):
            return self.inventory.running_accounts(rows, chrome, paths)

    def test_export_metadata_cannot_hide_a_unique_real_browser(self):
        rows = [self.real, self.export]
        self.assertEqual(self.inventory_for(rows, [self.flags]), {'account-user': 9301})
        self.assertEqual(self.inventory_for(rows, []), {})
        verified_export = {**self.real, 'profile':'music-export'}
        self.assertEqual(self.inventory.eligible_accounts([verified_export]), [])
        self.assertEqual(self.inventory_for([verified_export], [self.music]), {})

    def test_unlinked_duplicate_and_real_accounts_still_block_port_collisions(self):
        for other in (self.real, {'profile':'music-export-2'}, {'profile':'unknown'},
                      {**self.real, 'profile':'another'}):
            with self.subTest(other=other):
                self.assertEqual(self.inventory_for([self.real, self.export, other], [self.flags]), {})

    def test_port_alias_counts_as_conflict_but_never_proves_ownership(self):
        rows = [self.real, self.export]
        for flag in ('--remote-debugging-port=09301', '--remote-debugging-port=+09301',
                     '-remote-debugging-port=9301', '--remote-debugging-port= 9301 '):
            with self.subTest(flag=flag):
                self.assertEqual(self.inventory_for(rows, [self.flags, ['chrome', flag, self.music[2]]]), {})
                self.assertEqual(self.inventory_for(rows, [['chrome', flag, self.flags[2]]]), {})
        self.assertEqual(self.inventory_for(rows, [self.flags, self.music + ['--type=']]), {})
        self.assertEqual(self.inventory_for(rows, [self.flags, self.music + ['--type=renderer']]),
                         {'account-user': 9301})
        for alias in ('-user-data-dir=/profiles/music-export', '-remote-debugging-port=9302'):
            with self.subTest(alias=alias):
                self.assertEqual(self.inventory_for(rows, [self.flags + [alias]]), {})

    def test_export_process_and_conflicting_chrome_flags_are_never_ignored(self):
        for processes in ([self.music], [self.music, self.flags], [self.flags, self.flags],
                          [self.flags + ['--user-data-dir=/profiles/music-export']],
                          [self.flags + ['--remote-debugging-port=9302']],
                          [self.flags + ['--user-data-dir']],
                          [self.flags + ['--remote-debugging-port']],
                          [self.flags + ['--user-data-dir', '/profiles/music-export']],
                          [self.flags + ['--remote-debugging-port', '9302']],
                          [self.flags, ['chrome', '--remote-debugging-port', '9301']]):
            with self.subTest(processes=processes):
                self.assertEqual(self.inventory_for([self.real, self.export], processes), {})


class AccountInventory(unittest.TestCase):
    def test_browser_discovery_ignores_the_reserved_export_profile(self):
        adapter = SOURCE.parent.parent / 'flow/console/adapter.py'
        tree = ast.parse(adapter.read_text(encoding='utf-8'))
        cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == 'RealAdapter')
        discover = next(n for n in cls.body if isinstance(n, ast.FunctionDef) and n.name == 'discover')
        scope = {'re': re}
        exec(compile(ast.Module(body=[discover], type_ignores=[]), str(adapter), 'exec'), scope)
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            for name in ('music-export', 'account-2f8797411d41', 'real-unlinked'):
                (root / 'data/profiles' / name).mkdir(parents=True)
            self.assertEqual(scope['discover'](SimpleNamespace(root=root)),
                             ['account-2f8797411d41', 'real-unlinked'])

    def test_export_window_excluded_but_unlinked_real_account_retained(self):
        tree = ast.parse(SOURCE.read_text(encoding='utf-8'))
        fn = next(n for n in tree.body if isinstance(n, ast.FunctionDef) and n.name == 'account_rows')
        scope = dict(hashlib=hashlib, math=math, re=re,
                     identity_text=lambda value: str(value or '').strip(),
                     clean_text=lambda value, limit: str(value or '')[:limit],
                     numeric_time=lambda value: value if isinstance(value, (int, float)) else None)
        exec(compile(ast.Module(body=[fn], type_ignores=[]), str(SOURCE), 'exec'), scope)
        rows = scope['account_rows']({'accounts': [
            {'profile': 'music-export'}, {'profile': 'real-unlinked'},
            {'profile': 'real', 'email': 'a@example.test'}, {'profile': 'real'}]})
        self.assertEqual([row['profile'] for row in rows], ['real-unlinked', 'real'])
        self.assertEqual(rows[0]['gemini'], 'unlinked')

if __name__ == '__main__':
    unittest.main()
