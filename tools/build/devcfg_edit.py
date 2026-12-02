#!/usr/bin/env python3
"""Find the DEVCFG edits that turn off the WP hypervisor's memory clear and reset.

Radxa's WP DEVCFG sets `hyp_secure_mor_enabled = 1` for `/dev/hyp_config_oem`.
The hypervisor then clears memory and requests a hard reset after each unclean
start. Every supply cycle therefore runs the firmware twice. The edits set the
property to zero and replace the SHA-384 digest of its segment. The image
layout, metadata, and certificates stay unchanged. Secure boot is off on Dragon
Q6A, so the stale OEM signature is an image-format field.
"""
import hashlib
import struct

PROPERTY = b'hyp_secure_mor_enabled'
DEVICE = b'/dev/hyp_config_oem'
HASH_SEGMENT = 0x2000000
SEGMENT_TYPE_MASK = 0x7000000
PROPERTY_END = 0xff00ff00
DIGEST_SIZE = 48


def program_headers(image):
  if image[:6] != b'\x7fELF\x02\x01':
    raise ValueError('DEVCFG is not a 64-bit little-endian ELF')
  offset = struct.unpack_from('<Q', image, 32)[0]
  width, count = struct.unpack_from('<HH', image, 54)
  if width != 56 or not 0 < count <= 16 or offset + width * count > len(image):
    raise ValueError('Unsupported DEVCFG program headers')
  headers = [struct.unpack_from('<IIQQQQQQ', image, offset + width * index) for index in range(count)]
  if any(header[2] + header[5] > len(image) for header in headers):
    raise ValueError('DEVCFG segment exceeds the partition')
  return headers


def digest_table(image):
  """Return the hash-segment index and first digest offset. Check every stored digest."""
  headers = program_headers(image)
  matches = [index for index, header in enumerate(headers) if header[1] & SEGMENT_TYPE_MASK == HASH_SEGMENT]
  if len(matches) != 1:
    raise ValueError('Expected one DEVCFG hash segment')
  start = headers[matches[0]][2]
  fields = struct.unpack_from('<12I', image, start)
  # MBN v6, SHA-384, no Qualcomm signature, certificate chain, or metadata.
  if fields[1] != 6 or fields[2] or fields[3] or fields[10] or fields[5] != DIGEST_SIZE * len(headers):
    raise ValueError('Unsupported DEVCFG hash segment')
  table = start + 48 + fields[11]
  for index, header in enumerate(headers):
    stored = image[table + DIGEST_SIZE * index:table + DIGEST_SIZE * (index + 1)]
    expected = bytes(DIGEST_SIZE) if index == matches[0] else hashlib.sha384(image[header[2]:header[2] + header[5]]).digest()
    if stored != expected:
      raise ValueError('DEVCFG segment digest mismatch')
  return matches[0], table


def property_word(image):
  """Return the segment index and file offset of the property value."""
  def u32(offset):
    return struct.unpack_from('<I', image, offset)[0]

  def name(offset):
    return image[offset:image.index(b'\0', offset)]

  found = []
  for index, (kind, _, start, address, _, size, _, _) in enumerate(program_headers(image)):
    if kind != 1 or image.find(DEVICE + b'\0', start, start + size) < 0:
      continue

    def resolve(pointer, start=start, address=address, size=size):
      if not address <= pointer < address + size:
        raise ValueError('DEVCFG pointer leaves its segment')
      return start + pointer - address

    devices = resolve(struct.unpack_from('<Q', image, start + 8)[0])
    table = resolve(struct.unpack_from('<Q', image, devices)[0])
    names, limit = table + u32(table + 4), table + u32(table)
    entries = resolve(struct.unpack_from('<Q', image, devices + 24)[0])
    for entry in range(u32(devices + 16)):
      item = entries + entry * 40
      if name(resolve(struct.unpack_from('<Q', image, item)[0])) != DEVICE:
        continue
      field = table + u32(item + 12)
      while field + 8 <= limit and u32(field) != PROPERTY_END:
        header = u32(field)
        label = names + (header & 0x7fffff)
        if not header & 0x800000 or not names <= label < limit:
          raise ValueError('Unsupported DEVCFG property')
        if name(label) == PROPERTY:
          if header >> 24 != 2:
            raise ValueError('Unsupported DEVCFG property type')
          found.append((index, field + 4))
        field += 8
  if len(found) != 1:
    raise ValueError('Expected one hyp_secure_mor_enabled property')
  return found[0]


def apply(image, edits):
  result = bytearray(image)
  for edit in edits:
    before, after = bytes.fromhex(edit['before']), bytes.fromhex(edit['after'])
    start = edit['offset']
    if result[start:start + len(before)] != before:
      raise ValueError('DEVCFG differs from the validated image')
    result[start:start + len(after)] = after
  return bytes(result)


def edits(partition):
  """Return the validated edits for one stock DEVCFG partition."""
  hash_index, table = digest_table(partition)
  segment, offset = property_word(partition)
  if segment == hash_index or struct.unpack_from('<I', partition, offset)[0] != 1:
    raise ValueError('DEVCFG does not enable hyp_secure_mor_enabled')
  changed = bytearray(partition)
  struct.pack_into('<I', changed, offset, 0)
  header = program_headers(partition)[segment]
  digest = table + DIGEST_SIZE * segment
  result = [
    {'offset': digest, 'before': partition[digest:digest + DIGEST_SIZE].hex(),
     'after': hashlib.sha384(changed[header[2]:header[2] + header[5]]).hexdigest()},
    {'offset': offset, 'before': partition[offset:offset + 4].hex(), 'after': changed[offset:offset + 4].hex()},
  ]
  patched = apply(partition, result)
  # Parse the result again: every digest matches and the property reads zero.
  digest_table(patched)
  if struct.unpack_from('<I', patched, property_word(patched)[1])[0] != 0:
    raise ValueError('DEVCFG edit did not clear the property')
  return result
