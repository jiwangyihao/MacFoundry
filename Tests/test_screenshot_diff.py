# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Offline PNG fixtures exercise both decoders, module assertions and CLI exits."""
import hashlib
import importlib.util
import json
from pathlib import Path
import struct
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zlib

SCRIPT = Path(__file__).resolve().parents[1] / 'Verification/ScreenshotDiff/assert_diff.py'
spec = importlib.util.spec_from_file_location('assert_diff', SCRIPT)
diff = importlib.util.module_from_spec(spec)
spec.loader.exec_module(diff)

BLACK = bytes((0, 0, 0, 255))
RED = bytes((255, 0, 0, 255))
GRAY = bytes((80, 80, 80, 255))


def chunk(kind, payload):
    return struct.pack('>I', len(payload)) + kind + payload + struct.pack('>I', zlib.crc32(kind + payload))


def png(width, height, raw, *, color=6, depth=8, interlace=0, extra=b'', stream=None):
    header = struct.pack('>IIBBBBB', width, height, depth, color, 0, 0, interlace)
    packed = zlib.compress(raw) if stream is None else stream
    return (b'\x89PNG\r\n\x1a\n' + chunk(b'IHDR', header) + extra + chunk(b'IDAT', packed[:3])
            + chunk(b'IDAT', packed[3:]) + chunk(b'IEND', b''))


def filtered(rows, channels):
    """Encode successive rows with None, Sub, Up, Average and Paeth."""
    data = bytearray()
    prev = bytes(len(rows[0]))
    for mode, row in enumerate(rows):
        data.append(mode)
        for i, sample in enumerate(row):
            left = row[i - channels] if i >= channels else 0
            up = prev[i]
            corner = prev[i - channels] if i >= channels else 0
            target = left + up - corner
            nearest = min((left, up, corner), key=lambda x: abs(target - x))
            predictor = (0, left, up, (left + up) // 2, nearest)[mode]
            data.append((sample - predictor) % 256)
        prev = row
    return data


class ScreenshotDiffTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)

    def write(self, name, data):
        path = self.root / name
        path.write_bytes(data)
        return path

    def rgba(self, name, *rows, extra=b''):
        raw = b''.join(b'\0' + row for row in rows)
        return self.write(name, png(len(rows[0]) // 4, len(rows), raw, extra=extra))

    def cli(self, status, *args):
        python = [sys.executable, '-S'] if sys.flags.no_site else [sys.executable]
        run = subprocess.run([*python, SCRIPT, *args], cwd=self.root, capture_output=True,
                             text=True, timeout=10)
        self.assertEqual(run.returncode, status, (run.stdout, run.stderr))
        if status == 2:
            self.assertIn('error:', run.stderr)
            self.assertNotIn('Traceback', run.stderr)
            return run.stderr
        result = json.loads(run.stdout)
        self.assertEqual(result['passed'], status == 0)
        self.assertEqual(bool(result['failures']), status == 1)
        return result

    def check_formats(self):
        for color, channels in ((0, 1), (2, 3), (4, 2), (6, 4)):
            with self.subTest(color=color):
                rows = []
                expected = bytearray()
                for y in range(5):
                    row = bytearray()
                    for x in range(9):
                        v = (179 * x + 83 * y + 11 * x * y) % 256
                        rgb = bytes((v, 255 - v, v // 2)) if channels >= 3 else bytes([v])
                        alpha = bytes([(v * 7) % 256]) if channels in (2, 4) else b''
                        row.extend(rgb + alpha)
                        expected.extend((rgb if channels >= 3 else rgb * 3) + (alpha or b'\xff'))
                    rows.append(row)
                data = png(9, 5, filtered(rows, channels), color=color)
                image = diff.load_png(self.write('filtered.png', data))
                self.assertEqual((image.width, image.height), (9, 5))
                self.assertEqual(image.rgba, expected)
                self.assertEqual(image.sha256, hashlib.sha256(data).hexdigest())

    @patch.object(diff, 'Image', None)
    def test_stdlib_all_filters_and_color_types(self):
        self.check_formats()

    @unittest.skipIf(diff.Image is None, 'Pillow not installed')
    def test_pillow_all_filters_and_color_types(self):
        self.check_formats()

    @patch.object(diff, 'Image', None)
    def test_stdlib_transparency_and_repeated_up_row(self):
        for color, sample in ((0, b'\x0a'), (2, b'\x0a\x0a\x0a')):
            with self.subTest(color=color):
                raw = b'\0' + sample + bytes(len(sample)) + b'\2' + bytes(2 * len(sample))
                data = png(2, 2, raw, color=color, extra=chunk(b'tRNS', b'\0\x0a' * len(sample)))
                image = diff.load_png(self.write('transparent.png', data))
                self.assertEqual(image.rgba, (bytes((10, 10, 10, 0)) + BLACK) * 2)

    def test_out_of_range_transparency_never_matches_8_bit_samples(self):
        decoders = (None, diff.Image) if diff.Image is not None else (None,)
        for color, key, pixel in ((0, (256,), b'\0'), (2, (0, 65535, 0), b'\0\xff\0')):
            transparency = chunk(b'tRNS', struct.pack('>' + 'H' * len(key), *key))
            path = self.write('key.png', png(1, 1, b'\0' + pixel, color=color, extra=transparency))
            for decoder in decoders:
                with self.subTest(color=color, decoder=decoder), patch.object(diff, 'Image', decoder):
                    self.assertEqual(diff.load_png(path).rgba, pixel * (3 if color == 0 else 1) + b'\xff')
            duplicate = png(1, 1, b'\0' + pixel, color=color, extra=transparency * 2)
            with self.assertRaisesRegex(ValueError, 'transparency'):
                diff.load_png(self.write('duplicate.png', duplicate))

    @patch.object(diff, 'Image', None)
    def test_stdlib_rejects_corruption_and_unsupported_pngs(self):
        raw = b'\0' + RED
        valid = png(1, 1, raw)
        cases = {
            'signature': b'not a PNG', 'truncated': valid[:-2],
            'CRC': valid[:-1] + bytes([valid[-1] ^ 1]),
            'filter': png(1, 1, b'\5' + RED), 'depth': png(1, 1, raw, depth=16),
            'interlace': png(1, 1, raw, interlace=1), 'zero size': png(0, 1, raw),
            'short row': png(1, 1, raw[:-1]), 'extra row': png(1, 1, raw * 2),
            'broken zlib': png(1, 1, raw, stream=b'bad stream'),
            'truncated zlib': png(1, 1, raw, stream=zlib.compress(raw)[:-1]),
        }
        for name, data in cases.items():
            with self.subTest(case=name), self.assertRaises(ValueError):
                diff.load_png(self.write('invalid.png', data))

    def test_compare_rgba_metrics_and_inclusive_thresholds(self):
        a = self.rgba('a.png', BLACK * 3, BLACK * 3)
        b = self.rgba('b.png', bytes((0, 0, 0, 254)) + BLACK + bytes((1, 2, 3, 255)),
                      BLACK + bytes((24, 30, 0, 255, 0, 0, 0, 231)))
        result = self.cli(0, 'compare', a, b, '--min-changed-px', '4', '--max-changed-px', '4',
                          '--min-strong-px', '2', '--max-strong-px', '2')
        self.assertEqual(result['changedRatio'], 4 / 6)
        self.assertEqual(result['maxChannelDelta'], 30)
        self.assertEqual(result['meanChannelDelta'], 85 / 24)
        self.assertEqual(result['bbox'], [0, 0, 2, 1])
        self.assertEqual(result['strongBBox'], [1, 1, 2, 1])
        self.assertEqual(result['roi'], [0, 0, 3, 2])
        for options in ({'min_changed_px': 5}, {'max_changed_px': 3},
                        {'min_strong_px': 3}, {'max_strong_px': 1}):
            with self.subTest(options=options):
                self.assertFalse(diff.compare(a, b, **options)['passed'])
        self.assertEqual(diff.compare(a, b, channel_threshold=31)['strongChangedPixels'], 0)
        self.assertEqual(diff.compare(a, b, channel_threshold=0)['strongChangedPixels'], 4)

    def test_roi_clips_but_boxes_remain_absolute(self):
        a = self.rgba('a.png', BLACK * 3, BLACK * 3)
        b = self.rgba('b.png', RED + BLACK * 2, BLACK + GRAY + RED)
        clipped = self.cli(0, 'compare', a, b, '--roi', '-1,1,3,9', '--channel-threshold', '81')
        self.assertEqual(clipped['roi'], [0, 1, 2, 1])
        self.assertEqual(clipped['changedRatio'], 0.5)
        self.assertEqual(clipped['bbox'], [1, 1, 1, 1])
        self.assertEqual(clipped['strongBBox'], [])
        self.assertEqual(diff.compare(a, b, roi=(2, 0, 8, 1))['changedPixels'], 0)
        self.assertFalse(diff.compare(a, b, roi=(2, 0, 8, 1), expect_identical=True)['passed'])

    def test_size_delta_and_row_pitch_when_only_overlap_matches(self):
        a = self.rgba('wide.png', RED + BLACK, GRAY + BLACK)
        b = self.rgba('tall.png', RED, GRAY, BLACK)
        result = self.cli(0, 'compare', a, b, '--expect-size-delta', '-1,1', '--max-changed-px', '0')
        self.assertEqual(result['sizeDelta'], [-1, 1])
        self.assertEqual(result['roi'], [0, 0, 1, 2])
        self.assertEqual(result['bbox'], [])
        self.assertFalse(diff.compare(a, b, expect_size_delta=(0, 0))['passed'])
        self.assertFalse(diff.triplet(a, self.rgba('after.png', BLACK, BLACK), b)['passed'])

    def test_byte_identity_distinguishes_metadata_and_saves_failure_json(self):
        a = self.rgba('a.png', RED)
        b = self.rgba('b.png', RED, extra=chunk(b'tEXt', b'Title\0capture'))
        self.assertTrue(diff.compare(a, a, expect_identical=True)['passed'])
        output = self.root / 'reports' / 'compare.json'
        result = self.cli(1, 'compare', a, b, '--expect-identical', '--json-out', output)
        self.assertEqual(result['changedPixels'], 0)
        self.assertNotEqual(result['sha256A'], result['sha256B'])
        self.assertEqual(json.loads(output.read_text()), result)
        after = self.rgba('after.png', BLACK)
        self.assertTrue(diff.triplet(a, after, b)['passed'])
        self.assertFalse(diff.triplet(a, after, b, expect_identical_restore=True)['passed'])

    def test_triplet_requires_effect_reversal_and_clean_restore(self):
        a = self.rgba('a.png', RED * 2)
        b = self.rgba('b.png', GRAY * 2)
        c = self.rgba('c.png', RED + GRAY)
        args = ('triplet', '--before', a, '--after', b, '--unloaded')
        output = self.root / 'passed.json'
        result = self.cli(0, *args, a, '--min-effect-px', '2', '--min-effect-strong-px', '2',
                          '--expect-identical-restore', '--expect-desaturated-after', '--json-out', output)
        self.assertEqual(json.loads(output.read_text()), result)
        self.assertEqual(result['before_vs_after']['strongChangedPixels'], 2)
        self.assertEqual(result['after_vs_unloaded']['changedPixels'], 2)
        self.assertEqual(result['before_vs_unloaded']['changedPixels'], 0)
        self.assertFalse(diff.triplet(a, a, a)['passed'])
        self.assertFalse(diff.triplet(a, b, a, min_effect_px=3)['passed'])
        self.assertFalse(diff.triplet(a, b, a, min_effect_strong_px=3)['passed'])
        stuck = diff.triplet(a, b, b, max_restore_px=2)
        self.assertFalse(stuck['after_vs_unloaded']['passed'])
        self.assertFalse(stuck['passed'])
        dirty = self.cli(1, *args, c)
        self.assertFalse(dirty['before_vs_unloaded']['passed'])
        self.assertTrue(self.cli(0, *args, c, '--max-restore-px', '1')['passed'])

    def test_chroma_drop_and_recovery_are_independent_of_pixel_tolerance(self):
        def frame(chroma):
            return self.rgba(f'{chroma}.png', RED + bytes((chroma + 10, 10, 30, 255)))

        options = dict(roi=(1, 0, 1, 1), expect_desaturated_after=True, max_restore_px=1)
        base = frame(100)
        result = diff.triplet(base, frame(50), frame(95), **options)
        self.assertTrue(result['passed'], result['failures'])
        self.assertEqual(result['meanChroma'], {'before': 100, 'after': 50, 'unloaded': 95,
                                                'roi': [1, 0, 1, 1]})
        for effect, restored in ((51, 100), (85, 100), (120, 100), (49, 94), (49, 106)):
            with self.subTest(effect=effect, restored=restored):
                failed = diff.triplet(base, frame(effect), frame(restored), **options)
                self.assertFalse(failed['passed'])
                self.assertIn('meanChroma', failed['failures'][0])
        gray = self.rgba('gray.png', GRAY)
        black = self.rgba('black.png', BLACK)
        failed = diff.triplet(gray, black, gray, expect_desaturated_after=True)
        self.assertFalse(failed['passed'])
        self.assertIn('baseline chroma is zero', failed['failures'][0])

    def test_chroma_means_use_each_frames_nontransparent_count(self):
        hidden = bytes((0, 255, 0, 0))
        base = self.rgba('base.png', RED + BLACK + hidden * 2)
        effect = self.rgba('effect.png', bytes((60, 0, 0, 1)) + hidden * 3)
        restored = self.rgba('restored.png', (RED + BLACK) * 2)
        result = diff.triplet(base, effect, restored, max_restore_px=2, expect_desaturated_after=True)
        self.assertTrue(result['passed'], result['failures'])
        self.assertEqual(result['meanChroma'], {'before': 127.5, 'after': 60, 'unloaded': 127.5,
                                                'roi': [0, 0, 4, 1]})

    def test_fully_transparent_roi_fails_in_each_state(self):
        base = self.rgba('base.png', RED * 2)
        effect = self.rgba('effect.png', GRAY + RED)
        hidden = self.rgba('hidden.png', bytes((0, 255, 0, 0)) + RED)
        for state in ('before', 'after', 'unloaded'):
            with self.subTest(state=state):
                frames = dict(before=base, after=effect, unloaded=base)
                frames[state] = hidden
                result = diff.triplet(**frames, roi=(0, 0, 1, 1), max_restore_px=1,
                                      expect_desaturated_after=True)
                self.assertFalse(result['passed'])
                self.assertIsNone(result['meanChroma'][state])
                self.assertIn(f'{state} ROI has no nontransparent pixels', result['failures'][0])

    def test_chroma_ratio_overrides_and_inclusive_limits(self):
        def frame(chroma):
            return self.rgba(f'{chroma}.png', bytes((chroma, 0, 0, 255)))

        base = frame(100)
        args = ('triplet', '--before', base, '--expect-desaturated-after', '--max-restore-px', '1')
        custom = (*args, '--after', frame(85), '--unloaded', frame(110))
        self.cli(0, *custom, '--min-chroma-drop-ratio', '0.15', '--max-chroma-restore-drift', '0.1')
        self.cli(1, *custom, '--min-chroma-drop-ratio', '0.151', '--max-chroma-restore-drift', '0.1')
        self.cli(1, *custom, '--min-chroma-drop-ratio', '0.15', '--max-chroma-restore-drift', '0.099')
        full = (*args, '--after', frame(0), '--min-chroma-drop-ratio', '1')
        self.cli(0, *full, '--unloaded', base, '--max-chroma-restore-drift', '0')
        self.cli(0, *full, '--unloaded', frame(200), '--max-chroma-restore-drift', '1')
        self.cli(1, *full, '--unloaded', frame(101), '--max-chroma-restore-drift', '0')

    def test_invalid_chroma_ratios_are_usage_errors(self):
        base = self.rgba('base.png', RED)
        args = ('triplet', '--before', base, '--after', self.rgba('after.png', GRAY),
                '--unloaded', base, '--expect-desaturated-after')
        for flag, values in (('--min-chroma-drop-ratio', ('0', '-0.1', '1.01', 'nan')),
                             ('--max-chroma-restore-drift', ('-0.1', '1.01', 'inf', 'nan'))):
            for value in values:
                with self.subTest(flag=flag, value=value):
                    self.assertIn(flag, self.cli(2, *args, flag, value))

    def test_option_like_filenames_after_end_of_options(self):
        self.rgba('--roi', RED)
        self.rgba('--expect-size-delta', BLACK)
        result = self.cli(0, 'compare', '--roi', '-1,0,2,1', '--', '--roi', '--expect-size-delta')
        self.assertEqual(result['changedPixels'], 1)
        self.assertEqual(result['roi'], [0, 0, 1, 1])

    def test_cli_invalid_files_arguments_and_output_are_usage_errors(self):
        a = self.rgba('a.png', GRAY)
        original = a.read_bytes()
        invalid = self.write('interlaced.png', png(1, 1, b'\0' + GRAY, interlace=1))
        self.assertIn('interlaced', self.cli(2, 'compare', a, invalid))
        self.cli(2, 'compare', a, self.root / 'missing.png')
        for args in (('--roi', '0,0,0,1'), ('--roi', '5,0,2,1'), ('--roi', '0,0,1'),
                     ('--channel-threshold', '256'), ('--min-changed-px', '-1'),
                     ('--min-strong-px', '2', '--max-strong-px', '1'),
                     ('--expect-size-delta', 'bad'), ('--json-out', a)):
            with self.subTest(args=args):
                self.cli(2, 'compare', a, a, *args)
        self.assertEqual(a.read_bytes(), original)


if __name__ == '__main__':
    unittest.main()
