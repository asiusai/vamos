import json
import os
import struct
import unittest
import zlib
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import urlparse

from tools.flash.uboot_recipe import (
  NOR_SIZE,
  PARTITIONS,
  SECTOR,
  prepare,
  sha,
  validate,
)


def fixture():
  nor = bytearray(NOR_SIZE)
  reads = []
  for index, name in enumerate(['XBL', *sorted(PARTITIONS - {'XBL'})]):
    start = 256 if index == 0 else 1792 + index
    size = 1536 if index == 0 else 1
    entry = 8192 + index * 128
    nor[entry] = 1
    struct.pack_into('<QQ', nor, entry + 32, start, start + size - 1)
    encoded = name.encode('utf-16le')
    nor[entry + 56:entry + 56 + len(encoded)] = encoded
    nor[start * SECTOR:(start + 1) * SECTOR] = bytes([index + 1]) * SECTOR
    reads.append({'name': name, 'offset': start * SECTOR, 'size': SECTOR,
                  'sha256': sha(nor[start * SECTOR:(start + 1) * SECTOR])})
  nor[SECTOR:SECTOR + 8] = b'EFI PART'
  struct.pack_into('<I', nor, SECTOR + 12, 92)
  struct.pack_into('<QIII', nor, SECTOR + 72, 2, 128, 128, zlib.crc32(nor[8192:8192 + 128 * 128]))
  struct.pack_into('<I', nor, SECTOR + 16, zlib.crc32(nor[SECTOR:SECTOR + 92]))
  template = b'*' + bytes(SECTOR - 1)
  expected = bytearray(template)
  expected[64:80] = bytes([1]) * 16
  stock = next(read for read in reads if read['name'] == 'DEVCFG')
  devcfg = bytearray(nor[stock['offset']:stock['offset'] + SECTOR])
  edits = [{'offset': 8, 'before': devcfg[8:10].hex(), 'after': '0000'}, {'offset': 100, 'before': devcfg[100:101].hex(), 'after': 'ff'}]
  devcfg[8:10], devcfg[100:101] = bytes(2), b'\xff'
  manifest = {'manifest_version': 2, 'product': 'asius-v0', 'nor_size': NOR_SIZE, 'core_sha256': 'a' * 64,
              'variants': [{'label': 'test', 'reads': reads, 'decode': [],
                            'xbl': {'offset': 256 * SECTOR, 'size': 6 * 1024 * 1024},
                            'devcfg': {'offset': stock['offset'], 'size': SECTOR, 'edits': edits, 'result_sha256': sha(devcfg)},
                            'template': {'url': 'https://example.test/uboot.bin', 'size': len(template), 'sha256': sha(template)},
                            'result_sha256': sha(expected),
                            'copies': [{'source': 'XBL', 'offset': 100, 'size': 16, 'target': 64, 'xor': 0}]}]}
  return nor, manifest, template, expected


def install(nor, writes):
  for offset, payload in writes:
    nor[offset:offset + len(payload)] = payload


class UbootRecipeTest(unittest.TestCase):
  def test_writes_xbl_and_devcfg_and_preserves_every_other_nor_byte(self):
    nor, manifest, template, expected = fixture()
    before = bytes(nor)
    variant = manifest['variants'][0]
    xbl, devcfg = variant['xbl'], variant['devcfg']
    writes, digest = prepare(nor, manifest, lambda _: template)
    self.assertEqual([(offset, len(payload)) for offset, payload in writes], [(xbl['offset'], xbl['size']), (devcfg['offset'], SECTOR)])
    self.assertEqual(writes[0][1][:len(expected)], expected)
    self.assertEqual(writes[0][1][len(expected):], before[xbl['offset'] + len(expected):xbl['offset'] + xbl['size']])
    self.assertEqual(sha(writes[1][1]), devcfg['result_sha256'])
    self.assertEqual(nor, before)
    install(nor, writes)
    self.assertEqual(sha(nor), digest)
    changed = set(range(xbl['offset'], xbl['offset'] + xbl['size'])) | set(range(devcfg['offset'], devcfg['offset'] + SECTOR))
    self.assertTrue(all(nor[index] == before[index] for index in range(0, NOR_SIZE, 257) if index not in changed))
    self.assertEqual(nor[:xbl['offset']], before[:xbl['offset']])
    download = Mock(side_effect=AssertionError('No download expected'))
    self.assertEqual(prepare(nor, manifest, download), ([], sha(nor)))
    download.assert_not_called()

  def test_installed_uboot_gets_only_the_devcfg_change(self):
    nor, manifest, template, _ = fixture()
    writes, _ = prepare(nor, manifest, lambda _: template)
    install(nor, writes[:1])
    download = Mock(side_effect=AssertionError('No download expected'))
    writes, digest = prepare(nor, manifest, download)
    self.assertEqual([offset for offset, _ in writes], [manifest['variants'][0]['devcfg']['offset']])
    install(nor, writes)
    self.assertEqual(sha(nor), digest)

  def test_other_uboot_build_or_interrupted_installation_is_completed(self):
    nor, manifest, template, expected = fixture()
    xbl = manifest['variants'][0]['xbl']['offset']
    writes, digest = prepare(nor, manifest, lambda _: template)
    install(nor, writes)
    # The device firmware range is in place. Other bytes come from another build or a partial write.
    nor[xbl] ^= 0xff
    nor[xbl + 200:xbl + 216] = bytes(range(16))
    writes, repaired = prepare(nor, manifest, lambda _: template)
    self.assertEqual([offset for offset, _ in writes], [xbl])
    self.assertEqual(writes[0][1][:len(expected)], expected)
    install(nor, writes)
    self.assertEqual((sha(nor), repaired), (digest, digest))

  def test_unknown_xbl_with_a_changed_device_range_is_refused(self):
    nor, manifest, template, _ = fixture()
    xbl = manifest['variants'][0]['xbl']['offset']
    install(nor, prepare(nor, manifest, lambda _: template)[0])
    nor[xbl + 70] ^= 0xff
    with self.assertRaisesRegex(ValueError, 'not supported'):
      prepare(nor, manifest, lambda _: template)

  def test_partly_changed_devcfg_is_completed(self):
    nor, manifest, template, _ = fixture()
    devcfg = manifest['variants'][0]['devcfg']
    writes, digest = prepare(nor, manifest, lambda _: template)
    install(nor, writes[:1])
    first = devcfg['edits'][0]
    position = devcfg['offset'] + first['offset']
    nor[position:position + len(first['after']) // 2] = bytes.fromhex(first['after'])
    writes, repaired = prepare(nor, manifest, lambda _: template)
    self.assertEqual([offset for offset, _ in writes], [devcfg['offset']])
    install(nor, writes)
    self.assertEqual((sha(nor), repaired), (digest, digest))

  def test_changed_devcfg_gets_only_uboot(self):
    nor, manifest, template, _ = fixture()
    writes, _ = prepare(nor, manifest, lambda _: template)
    install(nor, writes[1:])
    writes, digest = prepare(nor, manifest, lambda _: template)
    self.assertEqual([offset for offset, _ in writes], [manifest['variants'][0]['xbl']['offset']])
    install(nor, writes)
    self.assertEqual(sha(nor), digest)

  def test_devcfg_change_must_match_signed_bytes_and_result(self):
    for failure in ('before', 'result'):
      nor, manifest, template, _ = fixture()
      devcfg = manifest['variants'][0]['devcfg']
      if failure == 'before':
        devcfg['edits'][1]['before'] = '00'
      else:
        devcfg['result_sha256'] = '0' * 64
      # A DEVCFG that the signed edits do not explain selects no firmware variant.
      with self.subTest(failure=failure), self.assertRaisesRegex(ValueError, 'not supported'):
        prepare(nor, manifest, lambda _, value=template: value)

  def test_invalid_devcfg_edits_are_rejected(self):
    for failure in ('overlap', 'hex', 'range', 'length', 'geometry', 'missing'):
      _, manifest, _, _ = fixture()
      devcfg = manifest['variants'][0]['devcfg']
      if failure == 'overlap':
        devcfg['edits'][1]['offset'] = 9
      elif failure == 'hex':
        devcfg['edits'][0]['after'] = 'ZZ00'
      elif failure == 'range':
        devcfg['edits'][1]['offset'] = SECTOR
      elif failure == 'length':
        devcfg['edits'][0]['after'] = '00'
      elif failure == 'geometry':
        devcfg['offset'] += SECTOR
      else:
        devcfg['edits'] = []
      with self.subTest(failure=failure), self.assertRaises(ValueError):
        validate(manifest)

  def test_unknown_firmware_is_rejected_before_downloading(self):
    nor, manifest, _, _ = fixture()
    nor[manifest['variants'][0]['reads'][4]['offset']] ^= 1
    download = Mock()
    with self.assertRaisesRegex(ValueError, 'not supported'):
      prepare(nor, manifest, download)
    download.assert_not_called()

  def test_invalid_gpt_template_and_result_hashes_are_rejected(self):
    for failure in ('gpt', 'template', 'result'):
      nor, manifest, template, _ = fixture()
      if failure == 'gpt':
        nor[8192] ^= 1
      elif failure == 'template':
        template = b'!' + template[1:]
      else:
        manifest['variants'][0]['result_sha256'] = '0' * 64
      with self.subTest(failure=failure), self.assertRaises(ValueError):
        prepare(nor, manifest, lambda _, value=template: value)

  def test_invalid_copy_and_duplicate_source_are_rejected(self):
    for failure in ('range', 'duplicate'):
      _, manifest, _, _ = fixture()
      if failure == 'range':
        manifest['variants'][0]['copies'][0]['target'] = SECTOR
      else:
        manifest['variants'][0]['reads'][1]['name'] = 'XBL'
      with self.subTest(failure=failure), self.assertRaises(ValueError):
        validate(manifest)

  @unittest.skipUnless(os.environ.get('UBOOT_REFERENCE_DIR'), 'Private firmware fixtures are not configured')
  def test_matches_browser_reference_images(self):
    root = Path(os.environ['UBOOT_REFERENCE_DIR'])
    manifest = json.loads((root / 'uboot.json').read_text())
    for path in json.loads((root / 'references.json').read_text()):
      with self.subTest(path=path):
        nor = Path(path).read_bytes()
        updated = bytearray(nor)
        download = lambda obj: (root / Path(urlparse(obj['url']).path).name).read_bytes()  # noqa: E731
        writes, digest = prepare(nor, manifest, download)
        install(updated, writes)
        self.assertEqual(sha(updated), digest)
        self.assertEqual(prepare(bytes(updated), manifest, Mock(side_effect=AssertionError('Unexpected download')))[0], [])
        # A stock XBL keeps Secure Launch data inside the firmware that U-Boot replaces. The flash tool holds
        # the backup for that case. From an installed U-Boot, a power cut can leave any part of the differing
        # sectors written, and the recipe must complete each state from the device alone.
        if Path(path).stem.endswith('-stock'):
          continue
        differing = [index for index in range(0, NOR_SIZE, SECTOR) if nor[index:index + SECTOR] != updated[index:index + SECTOR]]
        for count in (1, len(differing) // 2, len(differing) - 1):
          partial = bytearray(nor)
          for index in differing[:count]:
            partial[index:index + SECTOR] = updated[index:index + SECTOR]
          writes, repaired = prepare(bytes(partial), manifest, download)
          install(partial, writes)
          self.assertEqual((sha(partial), repaired), (digest, digest))


if __name__ == '__main__':
  unittest.main()
