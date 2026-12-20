"""Exercise UI-only argument validation and atomic writes without AppKit."""
import base64
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


PNG = base64.b64decode('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mNk+A8AAQUBAScY42YAAAAASUVORK5CYII=')


@unittest.skipUnless(shutil.which('swiftc'), 'requires Swift Foundation')
class SnapshotOutputTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        build = tempfile.TemporaryDirectory()
        cls.addClassCleanup(build.cleanup)
        root = Path(build.name)
        sources = Path(__file__).resolve().parents[1] / 'Apps/MacFoundryApp/Sources'
        catalog = (sources / 'CatalogModels.swift').read_text().split('struct CatalogEntry:', 1)[0]
        (root / 'Instances.swift').write_text(catalog.replace('import CryptoKit\n', ''))
        (root / 'main.swift').write_text('''
import Foundation
let args = Array(CommandLine.arguments.dropFirst())
let snapshot = args.first == "--simulate-insensitive"
    ? UIOnlySnapshot(arguments: Array(args.dropFirst()), caseSensitive: { _ in false })
    : UIOnlySnapshot(arguments: args)
guard let request = snapshot else { exit(2) }
let png = FileHandle.standardInput.readDataToEndOfFile()
try request.save(png, to: request.image)
let data = try request.result(bytes: png.count, width: 1, height: 1, error: nil)
if let report = request.report { try request.save(data, to: report) }
''')
        cls.exe = root / 'snapshot'
        subprocess.run(['swiftc', '-swift-version', '5', sources / 'Models.swift', root / 'Instances.swift',
                        root / 'main.swift', '-o', cls.exe], check=True, timeout=90)

    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        (self.root / 'real').mkdir()
        (self.root / 'alias').symlink_to('real', target_is_directory=True)

    def snapshot(self, image, report, *, simulate_insensitive=False):
        flags = ['--simulate-insensitive'] if simulate_insensitive else []
        return subprocess.run([self.exe, *flags, '--smoke-ui-only', '--smoke-snapshot', image, '--smoke-report', report],
                              cwd=self.root, input=PNG, timeout=5).returncode

    def test_rejects_same_output_before_writing(self):
        for image, report in [('real/out', 'alias/out'), ('alias/existing', 'real/existing'),
                              ('real/new/sub/out', 'alias/new/sub/out'), ('real/plain', './real/plain')]:
            with self.subTest(image=image, report=report):
                path = self.root / image
                if image == 'alias/existing':
                    path.write_bytes(b'preserve')
                before = path.read_bytes() if path.exists() else None
                status = self.snapshot(image, report)
                self.assertEqual(path.read_bytes() if path.exists() else None, before)
                self.assertEqual(status, 2)
        self.assertFalse((self.root / 'real/new').exists())

    def test_distinct_outputs_survive_both_writes(self):
        for image, report in [('alias/view.png', 'real/report.json'), ('real/a/out', 'alias/b/out')]:
            with self.subTest(image=image, report=report):
                self.assertEqual(self.snapshot(image, report), 0)
                self.assertEqual((self.root / image).read_bytes(), PNG)
                data = json.loads((self.root / report).read_bytes())
                self.assertEqual(data['screenshotBytes'], len(PNG))
                self.assertEqual(data['screenshotPath'], str(self.root / image))

    def test_case_only_outputs_follow_local_filesystem(self):
        image = self.root / 'real/view.png'
        report = self.root / 'alias/View.PNG'
        image.write_bytes(b'preserve')
        if report.exists():
            self.assertEqual(self.snapshot(image, report), 2)
            self.assertEqual(image.read_bytes(), b'preserve')
        else:
            self.assertEqual(self.snapshot(image, report), 0)
            self.assertEqual(image.read_bytes(), PNG)
            self.assertEqual(json.loads(report.read_bytes())['screenshotBytes'], len(PNG))
            self.assertEqual(self.snapshot('real/New/out', 'alias/new/out'), 0)
            self.assertEqual((self.root / 'real/New/out').read_bytes(), PNG)
            self.assertTrue(json.loads((self.root / 'real/new/out').read_bytes())['ok'])

    def test_simulated_insensitive_volume_rejects_before_either_write(self):
        image = self.root / 'real/view.png'
        image.write_bytes(b'preserve')
        for first, second in [('real/view.png', 'alias/View.PNG'), ('real/new/out', 'alias/NEW/OUT'),
                              ('real/New/sub/out', 'alias/new/sub/out'), ('real/Empty', 'real/empty')]:
            with self.subTest(first=first, second=second):
                self.assertEqual(self.snapshot(first, second, simulate_insensitive=True), 2)
                self.assertEqual(image.read_bytes(), b'preserve')
                self.assertEqual(list(image.parent.iterdir()), [image])

        self.assertEqual(self.snapshot('real/a/view.png', 'alias/b/View.PNG', simulate_insensitive=True), 0)
        self.assertEqual((self.root / 'real/a/view.png').read_bytes(), PNG)
        self.assertTrue(json.loads((self.root / 'real/b/View.PNG').read_bytes())['ok'])
