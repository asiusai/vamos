"""Apply the signed U-Boot recipes to a verified, complete NOR image.

Each recipe installs U-Boot in XBL and turns off the hypervisor's memory clear
and reset in DEVCFG. Both writes are checked against signed result hashes.
The flash tool uses this module over EDL. VamOS uses the same file on the
device, so it imports only the standard library.
"""

import hashlib
import lzma
import re
import struct
import zlib

NOR_SIZE = 32 * 1024 * 1024
HASH = re.compile(r'[a-f0-9]{64}')
HEX = re.compile(r'(?:[a-f0-9]{2}){1,64}')
SECTOR = 4096
PARTITIONS = {'XBL', 'XBL_CONFIG', 'AOP', 'TZ', 'DEVCFG', 'HYP', 'QUP', 'TZAPPS', 'CPUCP', 'SHRM', 'PLAT'}


def require(condition, message):
  if not condition:
    raise ValueError(message)


def sha(data):
  return hashlib.sha256(data).hexdigest()


def check_range(offset, size, limit):
  require(type(offset) is int and type(size) is int and offset >= 0 and size > 0 and offset + size <= limit,
          'Invalid firmware range')


def validate(manifest):
  require(manifest.get('manifest_version') == 2 and manifest.get('product') == 'asius-v0'
          and manifest.get('nor_size') == NOR_SIZE, 'Unsupported U-Boot manifest')
  require(HASH.fullmatch(manifest['core_sha256']) is not None, 'Invalid U-Boot core hash')
  require(isinstance(manifest['variants'], list) and 0 < len(manifest['variants']) <= 16, 'Invalid firmware variants')
  for variant in manifest['variants']:
    xbl, template = variant['xbl'], variant['template']
    check_range(xbl['offset'], xbl['size'], NOR_SIZE)
    require(xbl['size'] == 6 * 1024 * 1024 and xbl['offset'] % SECTOR == 0, 'Invalid XBL geometry')
    check_range(0, template['size'], xbl['size'])
    require(template['size'] % SECTOR == 0 and template['url'].startswith('https://'), 'Invalid firmware template')
    require(HASH.fullmatch(template['sha256']) is not None and HASH.fullmatch(variant['result_sha256']) is not None,
            'Invalid firmware hash')
    sources = {}
    require(len(variant['reads']) == len(PARTITIONS), 'Missing boot-chain checks')
    for source in variant['reads']:
      check_range(source['offset'], source['size'], NOR_SIZE)
      require(source['name'] in PARTITIONS and source['name'] not in sources and HASH.fullmatch(source['sha256']) is not None,
              'Invalid firmware input')
      sources[source['name']] = source['size']
    require(len(variant['decode']) <= 1, 'Invalid compressed firmware')
    for decoded in variant['decode']:
      require(decoded['source'] in sources and decoded['name'] not in sources, 'Invalid decompression source')
      check_range(decoded['offset'], decoded['size'], sources[decoded['source']])
      check_range(0, decoded['output_size'], NOR_SIZE)
      require(HASH.fullmatch(decoded['sha256']) is not None, 'Invalid decompressed hash')
      sources[decoded['name']] = decoded['output_size']
    devcfg = variant['devcfg']
    stock = next(source for source in variant['reads'] if source['name'] == 'DEVCFG')
    require(devcfg['offset'] == stock['offset'] and devcfg['size'] == stock['size'] and devcfg['offset'] % SECTOR == 0
            and HASH.fullmatch(devcfg['result_sha256']) is not None and devcfg['result_sha256'] != stock['sha256'],
            'Invalid DEVCFG change')
    changed = []
    require(isinstance(devcfg['edits'], list) and 0 < len(devcfg['edits']) <= 4, 'Invalid DEVCFG edits')
    for edit in devcfg['edits']:
      require(all(isinstance(edit[key], str) and HEX.fullmatch(edit[key]) is not None for key in ('before', 'after'))
              and len(edit['before']) == len(edit['after']), 'Invalid DEVCFG edit')
      check_range(edit['offset'], len(edit['after']) // 2, devcfg['size'])
      start, end = edit['offset'], edit['offset'] + len(edit['after']) // 2
      require(all(start >= right or end <= left for left, right in changed), 'Overlapping DEVCFG edits')
      changed.append((start, end))
    destinations = []
    require(0 < len(variant['copies']) < 64, 'Invalid firmware copies')
    for copy in variant['copies']:
      require(copy['source'] in sources and copy['xor'] in (0, 0x5a), 'Invalid copy source')
      check_range(copy['offset'], copy['size'], sources[copy['source']])
      check_range(copy['target'], copy['size'], template['size'])
      start, end = copy['target'], copy['target'] + copy['size']
      require(all(start >= right or end <= left for left, right in destinations), 'Overlapping firmware copies')
      destinations.append((start, end))


def partitions(nor):
  require(len(nor) == NOR_SIZE, 'Incomplete NOR backup')
  header = bytearray(nor[SECTOR:2 * SECTOR])
  require(header[:8] == b'EFI PART', 'Invalid NOR GPT')
  size, checksum = struct.unpack_from('<II', header, 12)
  struct.pack_into('<I', header, 16, 0)
  require(92 <= size <= SECTOR and zlib.crc32(header[:size]) == checksum, 'NOR GPT checksum mismatch')
  table_lba, count, entry_size, checksum = struct.unpack_from('<QIII', header, 72)
  require(table_lba == 2 and 0 < count <= 128 and entry_size == 128, 'Unsupported NOR GPT')
  table = nor[table_lba * SECTOR:table_lba * SECTOR + count * entry_size]
  require(zlib.crc32(table) == checksum, 'NOR partition checksum mismatch')
  result = {}
  for offset in range(0, len(table), entry_size):
    entry = table[offset:offset + entry_size]
    if not any(entry[:16]):
      continue
    start, end = struct.unpack_from('<QQ', entry, 32)
    name = entry[56:128].decode('utf-16le').rstrip('\0')
    require(name not in result and 6 <= start <= end < NOR_SIZE // SECTOR - 5, 'Invalid NOR partition')
    result[name] = (start * SECTOR, (end - start + 1) * SECTOR)
  return result


def changed_devcfg(nor, devcfg):
  """Return the DEVCFG partition with the signed edits applied.

  An interrupted installation can leave some edits written, so each range holds its bytes from before or after.
  """
  start = devcfg['offset']
  result = bytearray(nor[start:start + devcfg['size']])
  for edit in devcfg['edits']:
    before, after = bytes.fromhex(edit['before']), bytes.fromhex(edit['after'])
    require(result[edit['offset']:edit['offset'] + len(before)] in (before, after), 'DEVCFG differs from the validated image')
    result[edit['offset']:edit['offset'] + len(after)] = after
  require(sha(result) == devcfg['result_sha256'], 'Generated DEVCFG differs from the validated image')
  return bytes(result)


def sector_writes(offset, current, target):
  """Return one write for each run of sectors that differs."""
  writes = []
  for start in range(0, len(target), SECTOR):
    if current[start:start + SECTOR] == target[start:start + SECTOR]:
      continue
    if writes and writes[-1][0] + len(writes[-1][1]) == offset + start:
      writes[-1] = (writes[-1][0], writes[-1][1] + target[start:start + SECTOR])
    else:
      writes.append((offset + start, target[start:start + SECTOR]))
  return writes


def prepare(nor, manifest, download):
  """Return the verified writes and the SHA-256 of the complete NOR after them."""
  validate(manifest)
  parts = partitions(nor)
  for variant in manifest['variants']:
    xbl, devcfg = variant['xbl'], variant['devcfg']
    if parts.get('XBL') != (xbl['offset'], xbl['size']):
      continue
    sources = {}
    for source in variant['reads']:
      part = parts.get(source['name'])
      if part is None or part[0] != source['offset'] or (source['size'] > part[1] if source['name'] == 'XBL' else source['size'] != part[1]):
        break
      data = nor[source['offset']:source['offset'] + source['size']]
      # A current XBL or DEVCFG is accepted after every other boot partition matches.
      if source['name'] == 'DEVCFG':
        try:
          changed_devcfg(nor, devcfg)
        except ValueError:
          break
      elif source['name'] != 'XBL' and sha(data) != source['sha256']:
        break
      sources[source['name']] = data
    if len(sources) != len(PARTITIONS):
      continue
    existing = nor[xbl['offset']:xbl['offset'] + xbl['size']]
    complete = existing
    if sha(existing[:variant['template']['size']]) != variant['result_sha256']:
      template = variant['template']
      payload = bytearray(download(template))
      require(len(payload) == template['size'] and sha(payload) == template['sha256'], 'Invalid firmware template')
      for copy in variant['copies']:
        require(not any(payload[copy['target']:copy['target'] + copy['size']]), 'Template contains device firmware')
      expected = next(source['sha256'] for source in variant['reads'] if source['name'] == 'XBL')
      if sha(sources['XBL']) == expected:
        for decoded in variant['decode']:
          source = sources[decoded['source']][decoded['offset']:decoded['offset'] + decoded['size']]
          require(len(source) >= 13 and struct.unpack_from('<I', source, 1)[0] <= NOR_SIZE
                  and struct.unpack_from('<Q', source, 5)[0] == decoded['output_size'], 'Invalid LZMA size')
          decoder = lzma.LZMADecompressor(format=lzma.FORMAT_ALONE, memlimit=64 * 1024 * 1024)
          data = decoder.decompress(source, max_length=decoded['output_size'] + 1)
          require(decoder.eof and len(data) == decoded['output_size'] and sha(data) == decoded['sha256'], 'Invalid decompressed firmware')
          sources[decoded['name']] = data
        for copy in variant['copies']:
          start, end = copy['target'], copy['target'] + copy['size']
          source = sources[copy['source']][copy['offset']:copy['offset'] + copy['size']]
          payload[start:end] = bytes(value ^ copy['xor'] for value in source)
        require(sha(payload) == variant['result_sha256'], 'Generated firmware differs from the validated image')
      else:
        # Another U-Boot build, or an interrupted installation: the device firmware
        # ranges can already be in place. The signed result hash decides.
        for copy in variant['copies']:
          start, end = copy['target'], copy['target'] + copy['size']
          payload[start:end] = existing[start:end]
        if sha(payload) != variant['result_sha256']:
          continue
      complete = bytes(payload) + existing[len(payload):]
    # Program the complete XBL, including its original tail. DEVCFG needs only its changed sectors.
    writes = [(xbl['offset'], complete)] if complete != existing else []
    if sha(sources['DEVCFG']) != devcfg['result_sha256']:
      writes += sector_writes(devcfg['offset'], sources['DEVCFG'], changed_devcfg(nor, devcfg))
    # Hash the result without a second copy of the image: the device runs this with a memory limit.
    digest, position, view = hashlib.sha256(), 0, memoryview(nor)
    for offset, data in sorted(writes):
      digest.update(view[position:offset])
      digest.update(data)
      position = offset + len(data)
    digest.update(view[position:])
    return writes, digest.hexdigest()
  raise ValueError('This boot firmware revision is not supported. Nothing was written.')
