from hashlib import sha256
import json
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest

from verify_task3_optional import acceptance_result, git_status_entries, http_result, unit_result, verify_catalog


class VerifyTask3OptionalTest(unittest.TestCase):
    def test_status_preserves_unicode_spaces_and_rename_source(self):
        self.assertEqual(git_status_entries(' M README.md\0R  新 文件.py\0旧 文件.py\0?? tests/a.py\0'), [
            {'status': ' M', 'path': 'README.md'},
            {'status': 'R ', 'path': '新 文件.py', 'original_path': '旧 文件.py'},
            {'status': '??', 'path': 'tests/a.py'},
        ])

    def test_catalog_detects_hash_only_change_and_extra_files(self):
        with TemporaryDirectory() as tmp:
            archive = Path(tmp)
            payload = archive / 'sample.json'
            payload.write_bytes(b'old')
            catalog = {'sample.json': {'sha256': sha256(b'old').hexdigest(), 'bytes': 3}}
            (archive / 'index.json').write_text(json.dumps({'archive_files': catalog}), encoding='utf-8')
            self.assertEqual(verify_catalog(archive), catalog)
            payload.write_bytes(b'new')
            with self.assertRaisesRegex(ValueError, 'sample.json'):
                verify_catalog(archive)
            payload.write_bytes(b'old')
            (archive / 'unexpected').touch()
            with self.assertRaisesRegex(ValueError, 'unexpected'):
                verify_catalog(archive)

    def test_unit_receipt_rejects_skips_and_empty_discovery(self):
        self.assertEqual(unit_result('Ran 17 tests in 0.3s\n\nOK\n', ['-m', 'unittest'])['passed'], 17)
        for output in ('Ran 0 tests in 0s\n\nOK\n', 'Ran 2 tests in 0s\n\nOK (skipped=1)\n'):
            with self.assertRaises(ValueError):
                unit_result(output, [])

    def test_acceptance_requires_all_three_scores(self):
        self.assertEqual(acceptance_result('Archived SQL verified: pre 10/10, post 10/10, both 10/10.\n')['both'],
                         '10/10')
        with self.assertRaises(ValueError):
            acceptance_result('Archived SQL verified: pre 10/10, post 10/10, both 9/10.')

    def test_http_requires_fixture_success_and_preserves_record_directory(self):
        output = 'PASS: catalog, nested execution. D:\\code with spaces\\fixture-1\n'
        chain = 'ChainKeyProcessor  : CHAIN_OPEN_TIME => timestamp\n'
        receipt = http_result(output, chain * 13)
        self.assertEqual(receipt['http_requests'], 13)
        self.assertEqual(receipt['checks'], 'catalog, nested execution')
        self.assertEqual(receipt['records_directory'], r'D:\code with spaces\fixture-1')
        with self.assertRaises(ValueError):
            http_result('server exited without fixture completion', chain * 13)
        with self.assertRaisesRegex(ValueError, '12/13'):
            http_result(output, chain * 12)


if __name__ == '__main__':
    unittest.main()
