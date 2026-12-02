import hashlib
import struct
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import devcfg_edit  # noqa: E402

CONFIG_ADDRESS = 0x805fd000


def config_segment(value=1, properties=((b'hyp_other', 7), (devcfg_edit.PROPERTY, None))):
  """Build the minimal device table: one device with two 32-bit properties."""
  names, fields = b'', b''
  for name, number in properties:
    fields += struct.pack('<II', 0x02800000 | len(names), value if number is None else number)
    names += name + b'\0'
  fields += struct.pack('<I', devcfg_edit.PROPERTY_END)
  table_offset, device_offset, name_offset = 0x40, 0x20, 0x100
  table = struct.pack('<II', 8 + len(fields) + len(names), 8 + len(fields)) + fields + names
  segment = bytearray(0x200)
  struct.pack_into('<Q', segment, 8, CONFIG_ADDRESS + 0x10)
  struct.pack_into('<QQIQ', segment, 0x10, CONFIG_ADDRESS + table_offset, 0, 1, 0)
  struct.pack_into('<Q', segment, 0x10 + 24, CONFIG_ADDRESS + 0x180)
  segment[table_offset:table_offset + len(table)] = table
  struct.pack_into('<QII', segment, 0x180, CONFIG_ADDRESS + name_offset, 0, 8)
  segment[name_offset:name_offset + len(devcfg_edit.DEVICE) + 1] = devcfg_edit.DEVICE + b'\0'
  del device_offset
  return bytes(segment)


def image(config):
  headers = [(0, 0x7000000, 0, 0, 0, 0x120, 0, 0), (0, 0x2200000, 0x1000, 0x805fe000, 0x805fe000, 0, 0x1000, 0x1000),
             (1, 6, 0x2000, CONFIG_ADDRESS, CONFIG_ADDRESS, len(config), len(config), 0x1000)]
  metadata = bytes(120)
  size = 48 + len(metadata) + 48 * len(headers)
  headers[1] = headers[1][:5] + (size,) + headers[1][6:]
  data = bytearray(0x2000 + len(config))
  data[:6] = b'\x7fELF\x02\x01'
  struct.pack_into('<Q', data, 32, 64)
  struct.pack_into('<HH', data, 54, 56, len(headers))
  for index, header in enumerate(headers):
    struct.pack_into('<IIQQQQQQ', data, 64 + 56 * index, *header)
  data[0x2000:] = config
  struct.pack_into('<12I', data, 0x1000, 0, 6, 0, 0, size - 48, 48 * len(headers), 0xffffffff, 0, 0xffffffff, 0, 0, len(metadata))
  table = 0x1000 + 48 + len(metadata)
  for index, header in enumerate(headers):
    if index != 1:
      data[table + 48 * index:table + 48 * (index + 1)] = hashlib.sha384(data[header[2]:header[2] + header[5]]).digest()
  return bytes(data) + b'\xff' * 0x1000


class DevcfgEditTest(unittest.TestCase):
  def test_clears_the_property_and_updates_only_its_digest(self):
    stock = image(config_segment())
    edits = devcfg_edit.edits(stock)
    changed = devcfg_edit.apply(stock, edits)
    self.assertEqual([len(edit['after']) // 2 for edit in edits], [48, 4])
    self.assertEqual(sum(a != b for a, b in zip(stock, changed, strict=True)), 49)
    devcfg_edit.digest_table(changed)
    self.assertEqual(struct.unpack_from('<I', changed, devcfg_edit.property_word(changed)[1])[0], 0)
    self.assertEqual(changed[-0x1000:], stock[-0x1000:])

  def test_rejects_images_without_the_enabled_property(self):
    cases = {
      'disabled': image(config_segment(0)),
      'absent': image(config_segment(properties=((b'hyp_other', 7),))),
      'duplicate': image(config_segment(properties=((devcfg_edit.PROPERTY, None), (devcfg_edit.PROPERTY, None)))),
    }
    damaged = bytearray(image(config_segment()))
    damaged[0x2000 + 0x1f0] ^= 1
    cases['digest'] = bytes(damaged)
    for name, data in cases.items():
      with self.subTest(case=name), self.assertRaises(ValueError):
        devcfg_edit.edits(data)

  def test_apply_checks_the_bytes_before_each_edit(self):
    stock = image(config_segment())
    edits = devcfg_edit.edits(stock)
    with self.assertRaises(ValueError):
      devcfg_edit.apply(devcfg_edit.apply(stock, edits), edits)


if __name__ == '__main__':
  unittest.main()
