#!/usr/bin/env python3
# This Source Code Form is subject to the terms of the Mozilla Public
# License, v. 2.0. If a copy of the MPL was not distributed with this
# file, You can obtain one at https://mozilla.org/MPL/2.0/.
"""Assert PNG screenshot differences without requiring Pillow.

compare() and triplet() accept paths or decoded screenshots. Pixel metrics use
RGBA in the common rectangle, with no scaling or compositing. Boxes are inclusive
[left, top, right, bottom] in image coordinates, or [] for no changes. Size and
SHA-256 assertions always cover the original files, independent of the ROI.
"""
import argparse
from fractions import Fraction
import hashlib
import io
import json
from pathlib import Path
import struct
import sys
from typing import NamedTuple, Union
import zlib

try:
    from PIL import Image
except ImportError:
    Image = None


class Screenshot(NamedTuple):
    width: int
    height: int
    rgba: Union[bytes, bytearray]
    sha256: str


def _chunks(data):
    if not data.startswith(b'\x89PNG\r\n\x1a\n'):
        raise ValueError('not a PNG file')
    view = memoryview(data)
    pos = 8
    while pos + 12 <= len(data):
        length, kind = struct.unpack_from('>I4s', data, pos)
        end = pos + 8 + length
        if end + 4 > len(data):
            raise ValueError('truncated PNG chunk')
        if zlib.crc32(view[pos + 4:end]) != struct.unpack_from('>I', data, end)[0]:
            raise ValueError(f'invalid CRC for PNG chunk {kind!r}')
        if kind == b'IEND':
            if length or end + 4 != len(data):
                raise ValueError('invalid PNG end')
            return
        yield kind, view[pos + 8:end]
        pos = end + 4
    raise ValueError('missing PNG end')


def _paeth(left, up, corner):
    pa, pb, pc = abs(up - corner), abs(left - corner), abs(left + up - 2 * corner)
    if pa <= pb and pa <= pc:
        return left
    return up if pb <= pc else corner


def _decode_rows(idat, width, height, channels, transparent):
    stride = width * channels
    expected = (stride + 1) * height
    decoder = zlib.decompressobj()
    compressed = idat[0] if len(idat) == 1 else b''.join(idat)
    raw = memoryview(decoder.decompress(compressed, expected + 1))
    if len(raw) != expected or not decoder.eof or decoder.unused_data:
        raise ValueError('invalid PNG scanline data')

    pixels = bytearray(width * height * 4)
    out = memoryview(pixels)
    previous = zeros = bytes(stride)
    opaque = b'\xff' * width if channels in (1, 3) else None
    for y in range(height):
        pos = y * (stride + 1)
        mode = raw[pos]
        row = bytearray(raw[pos + 1:pos + 1 + stride])
        if mode == 1:  # Sub
            for i in range(channels, stride):
                row[i] = (row[i] + row[i - channels]) & 255
        elif mode == 2:  # Up; identical rows are common in screenshots.
            if row == zeros:
                row = previous
            else:
                for i in range(stride):
                    row[i] = (row[i] + previous[i]) & 255
        elif mode in (3, 4):  # Average or Paeth
            for i in range(stride):
                left = row[i - channels] if i >= channels else 0
                up = previous[i]
                if mode == 3:
                    predictor = (left + up) // 2
                else:
                    predictor = _paeth(left, up, previous[i - channels] if i >= channels else 0)
                row[i] = (row[i] + predictor) & 255
        elif mode != 0:
            raise ValueError(f'invalid PNG filter {mode}')
        previous = row
        dest = out[y * width * 4:(y + 1) * width * 4]
        if channels == 4:
            dest[:] = row
        else:
            if channels == 3:
                for c in range(3):
                    dest[c::4] = row[c::3]
            else:
                dest[0::4] = dest[1::4] = dest[2::4] = row[::channels]
            dest[3::4] = row[1::2] if channels == 2 else opaque
            if transparent is not None:
                for x in range(width):
                    if row.startswith(transparent, x * channels):
                        dest[4 * x + 3] = 0
    return pixels


def _decode_png(data):
    chunks = _chunks(data)
    kind, header = next(chunks, (None, None))
    if kind != b'IHDR' or len(header) != 13:
        raise ValueError('missing or malformed PNG header')
    width, height, depth, color, compression, filtering, interlace = struct.unpack('>IIBBBBB', header)
    if not width or not height or width * height > 64 * 1024 * 1024:
        raise ValueError('invalid PNG dimensions or screenshot exceeds 64 megapixels')
    channels = {0: 1, 2: 3, 4: 2, 6: 4}.get(color)
    if not channels or depth != 8 or compression or filtering:
        raise ValueError('expected an 8-bit grayscale, gray-alpha, RGB or RGBA PNG')
    if interlace:
        raise ValueError('interlaced PNG is not supported')
    idat = []
    ended = False
    samples = None
    transparent = None
    for kind, payload in chunks:
        if kind == b'IDAT':
            if ended:
                raise ValueError('nonconsecutive PNG data chunks')
            idat.append(payload)
            continue
        ended = bool(idat)
        if kind == b'tRNS':
            if ended or samples is not None or color not in (0, 2) or len(payload) != 2 * channels:
                raise ValueError('invalid PNG transparency chunk')
            samples = struct.unpack('>' + 'H' * channels, payload)
            transparent = None if any(v > 255 for v in samples) else bytes(samples)
        elif kind != b'PLTE' and not kind[0] & 32:
            raise ValueError(f'unexpected critical PNG chunk {kind!r}')
    if not idat:
        raise ValueError('missing PNG data')
    if Image is None:
        rgba = _decode_rows(idat, width, height, channels, transparent)
    else:
        with Image.open(io.BytesIO(data), formats=('PNG',)) as image:
            if samples is not None and transparent is None:
                # An out-of-range key cannot match; never truncate it to eight bits.
                image.info.pop('transparency', None)
            rgba = (image if image.mode == 'RGBA' else image.convert('RGBA')).tobytes()
    return width, height, rgba


def load_png(path, reference=None):
    """Decode once; a byte-identical capture can reuse an earlier decoded image."""
    if isinstance(path, Screenshot):
        return path
    data = Path(path).read_bytes()
    digest = hashlib.sha256(data).hexdigest()
    if reference is not None and digest == reference.sha256:
        return reference
    try:
        return Screenshot(*_decode_png(data), digest)
    except (ValueError, OSError, zlib.error) as exc:
        raise ValueError(f'{path}: {exc}') from exc


def _clip(roi, *images):
    width = min(image.width for image in images)
    height = min(image.height for image in images)
    if roi is None:
        return [0, 0, width, height]
    x, y, w, h = roi
    left, top = max(0, x), max(0, y)
    right, bottom = min(width, x + w), min(height, y + h)
    if left >= right or top >= bottom:
        raise ValueError('ROI must have positive area inside the common image bounds')
    return [left, top, right - left, bottom - top]


def _rows(image, roi):
    x, y, w, h = roi
    pixels = memoryview(image.rgba)
    for row in range(y, y + h):
        start = (row * image.width + x) * 4
        yield pixels[start:start + w * 4]


def _include(box, x, y):
    if not box:
        box.extend((x, y, x, y))
    else:
        box[0] = min(x, box[0])
        box[2] = max(x, box[2])
        box[3] = y  # Scanned top to bottom.


def _metrics(a, b, roi, threshold):
    x0, y0, w, h = roi
    changed = strong = maximum = total = 0
    box, strong_box = [], []
    if a is not b:
        for y, (left, right) in enumerate(zip(_rows(a, roi), _rows(b, roi)), y0):
            if left == right:
                continue
            for x, (p, q) in enumerate(zip(left.cast('I'), right.cast('I')), x0):
                if p == q:
                    continue
                i = (x - x0) * 4
                dr = abs(left[i] - right[i])
                dg = abs(left[i + 1] - right[i + 1])
                db = abs(left[i + 2] - right[i + 2])
                da = abs(left[i + 3] - right[i + 3])
                delta = max(dr, dg, db, da)
                total += dr + dg + db + da
                maximum = max(maximum, delta)
                changed += 1
                _include(box, x, y)
                if delta >= threshold:
                    strong += 1
                    _include(strong_box, x, y)
    return {
        'widthA': a.width, 'heightA': a.height, 'widthB': b.width, 'heightB': b.height,
        'sizeDelta': [b.width - a.width, b.height - a.height],
        'sha256A': a.sha256, 'sha256B': b.sha256,
        'changedPixels': changed, 'strongChangedPixels': strong, 'changedRatio': changed / (w * h),
        'maxChannelDelta': maximum, 'meanChannelDelta': total / (w * h * 4),
        'bbox': box, 'strongBBox': strong_box, 'roi': roi,
    }


def compare(a, b, *, roi=None, channel_threshold=24, min_changed_px=0, max_changed_px=None,
            min_strong_px=0, max_strong_px=None, expect_identical=False, expect_size_delta=None):
    """Measure the overlap of A and B. A changed pixel is strong at or above the threshold."""
    if not 0 <= channel_threshold <= 255:
        raise ValueError('channel threshold must be in 0..255')
    bounds = [('changedPixels', min_changed_px, max_changed_px),
              ('strongChangedPixels', min_strong_px, max_strong_px)]
    for key, minimum, maximum in bounds:
        if minimum < 0 or (maximum is not None and maximum < minimum):
            raise ValueError(f'{key} requires 0 <= minimum <= maximum')
    a = load_png(a)
    b = load_png(b, a)
    result = _metrics(a, b, _clip(roi, a, b), channel_threshold)
    failures = []
    for key, minimum, maximum in bounds:
        actual = result[key]
        if actual < minimum:
            failures.append(f'{key} {actual} < minimum {minimum}')
        if maximum is not None and actual > maximum:
            failures.append(f'{key} {actual} > maximum {maximum}')
    if expect_identical and a.sha256 != b.sha256:
        failures.append('SHA-256 mismatch: files are not identical')
    if expect_size_delta is not None and result['sizeDelta'] != list(expect_size_delta):
        failures.append(f"sizeDelta {result['sizeDelta']} != expected {list(expect_size_delta)}")
    result.update(passed=not failures, failures=failures)
    return result


def _mean_chroma(image, roi):
    total = count = 0
    for row in _rows(image, roi):
        for r, g, b, alpha in struct.iter_unpack('4B', row):
            if alpha:
                total += max(r, g, b) - min(r, g, b)
                count += 1
    # Preserve exact means until comparing ratios, even with different visible areas.
    return Fraction(total, count) if count else None


def triplet(before, after, unloaded, *, roi=None, channel_threshold=24, min_effect_px=1,
            min_effect_strong_px=0, max_restore_px=0, expect_identical_restore=False,
            expect_desaturated_after=False, min_chroma_drop_ratio=0.5,
            max_chroma_restore_drift=0.05):
    """Require a visible effect, a change at unload and a return to the baseline."""
    if not 0 < min_chroma_drop_ratio <= 1:
        raise ValueError('--min-chroma-drop-ratio must be in (0, 1]')
    if not 0 <= max_chroma_restore_drift <= 1:
        raise ValueError('--max-chroma-restore-drift must be in [0, 1]')
    before = load_png(before)
    after = load_png(after, before)
    unloaded = load_png(unloaded, before)
    options = dict(roi=roi, channel_threshold=channel_threshold)
    result = {
        'before_vs_after': compare(before, after, min_changed_px=min_effect_px,
                                   min_strong_px=min_effect_strong_px, **options),
        'after_vs_unloaded': compare(after, unloaded, min_changed_px=1, **options),
        'before_vs_unloaded': compare(before, unloaded, max_changed_px=max_restore_px,
                                      expect_size_delta=(0, 0),
                                      expect_identical=expect_identical_restore, **options),
    }
    failures = [f'{pair}: {reason}' for pair, metrics in result.items() for reason in metrics['failures']]
    if expect_desaturated_after:
        area = _clip(roi, before, after, unloaded)
        base = _mean_chroma(before, area)
        effect = base if after is before else _mean_chroma(after, area)
        restored = base if unloaded is before else _mean_chroma(unloaded, area)
        means = {'roi': area}
        for state, mean in (('before', base), ('after', effect), ('unloaded', restored)):
            means[state] = float(mean) if mean is not None else None
            if mean is None:
                failures.append(f'meanChroma: {state} ROI has no nontransparent pixels')
        result['meanChroma'] = means
        if base == 0:
            failures.append('meanChroma: baseline chroma is zero')
        if base and effect is not None:
            drop = float((base - effect) / base)
            if drop < min_chroma_drop_ratio:
                failures.append(f'meanChroma: after drop {drop:g} < minimum {min_chroma_drop_ratio:g}')
        if base and restored is not None:
            drift = float(abs(restored - base) / base)
            if drift > max_chroma_restore_drift:
                failures.append(f'meanChroma: unloaded drift {drift:g} > maximum {max_chroma_restore_drift:g}')
    result.update(passed=not failures, failures=failures)
    return result


def _numbers(count):
    def parse(text):
        values = tuple(map(int, text.split(',')))
        if len(values) != count:
            raise argparse.ArgumentTypeError(f'expected {count} comma-separated integers')
        return values
    return parse


def _arguments(argv):
    # argparse otherwise treats a signed tuple such as -8,0 as another option.
    args = iter(argv)
    for arg in args:
        if arg == '--':
            yield arg
            yield from args
            return
        if arg in ('--roi', '--expect-size-delta'):
            yield arg + '=' + next(args, '')
        else:
            yield arg


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(required=True)
    pair = commands.add_parser('compare', help='measure two PNGs and apply optional assertions')
    pair.set_defaults(run=compare)
    pair.add_argument('a', metavar='A')
    pair.add_argument('b', metavar='B')
    for kind in ('changed', 'strong'):
        pair.add_argument(f'--min-{kind}-px', type=int, default=0)
        pair.add_argument(f'--max-{kind}-px', type=int)
    pair.add_argument('--expect-identical', action='store_true', help='require equal file SHA-256')
    pair.add_argument('--expect-size-delta', type=_numbers(2), metavar='DX,DY', help='B minus A')
    states = commands.add_parser('triplet', help='assert effect, unload and restoration')
    states.set_defaults(run=triplet)
    for name in ('before', 'after', 'unloaded'):
        states.add_argument('--' + name, required=True, metavar='PNG')
    states.add_argument('--min-effect-px', type=int, default=1)
    states.add_argument('--min-effect-strong-px', type=int, default=0)
    states.add_argument('--max-restore-px', type=int, default=0)
    states.add_argument('--expect-identical-restore', action='store_true', help='require equal file SHA-256')
    states.add_argument('--expect-desaturated-after', action='store_true',
                        help='check mean RGB range of nontransparent pixels in each state')
    states.add_argument('--min-chroma-drop-ratio', type=float, default=0.5,
                        help='minimum relative drop from baseline in (0, 1] (default: %(default)s)')
    states.add_argument('--max-chroma-restore-drift', type=float, default=0.05,
                        help='maximum relative drift from baseline in [0, 1] (default: %(default)s)')
    for command in (pair, states):
        command.add_argument('--roi', type=_numbers(4), metavar='X,Y,W,H', help='clip to common bounds')
        command.add_argument('--channel-threshold', type=int, default=24,
                             help='minimum strong RGBA delta (default: 24)')
        command.add_argument('--json-out', type=Path, metavar='PATH', help='also write the JSON to PATH')
    options = vars(parser.parse_args(list(_arguments(sys.argv[1:] if argv is None else argv))))
    run, output = options.pop('run'), options.pop('json_out')
    try:
        result = run(**options)
        text = json.dumps(result, indent=2)
        if output is not None:
            if output.exists() and any(output.samefile(p) for p in options.values() if isinstance(p, str)):
                raise ValueError('JSON output cannot overwrite a screenshot')
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_text(text + '\n', encoding='utf-8')
    except (OSError, ValueError) as exc:
        parser.error(str(exc))
    print(text)
    return 0 if result['passed'] else 1


if __name__ == '__main__':
    sys.exit(main())
