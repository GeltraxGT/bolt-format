/*
 * Bolt Format v1 — JavaScript codec (schema-less encoder, full decoder).
 *
 * Mirrors CONTRACT.md in this repository. Cross-language parity vectors
 * live in tests/vectors.json and are verified by the coordinator against
 * the Python reference implementation.
 *
 * Encoding rules implemented here:
 *   - Header: "BOLT", version 1, flags (0x01 = dictionary present).
 *   - Interning: a string is interned when it occurs as a map key, or
 *     when the same string value occurs at least twice in the document.
 *     Dictionary ids follow first-occurrence order in a depth-first,
 *     key-before-value traversal. Every occurrence of an interned string
 *     (key or value) uses tag 0x06.
 *   - Map/array offset tables: u32 little-endian offsets relative to the
 *     byte immediately after the offset table.
 *   - Integers: zigzag varint. JS numbers that are integer-valued encode
 *     as ints (except -0, which encodes as float64 to preserve its sign);
 *     non-integers, NaN and infinities encode as float64. BigInt values
 *     encode as arbitrary-precision ints. Decoding an int returns a
 *     Number when it fits in the safe-integer range, otherwise a BigInt.
 *   - Uint8Array encodes as the bytes tag (0x07) and decodes back to a
 *     fresh Uint8Array.
 *   - The decoder also understands schema records (tag 0x0A) and the
 *     schema registry, so documents produced by the Python schema mode
 *     can be read here. This encoder never emits schemas.
 */
(function (global) {
  'use strict';

  var MAX_DEPTH = 512;
  var MAGIC = [0x42, 0x4f, 0x4c, 0x54]; // "BOLT"
  var TAG_NAMES = {
    0x00: 'null', 0x01: 'false', 0x02: 'true', 0x03: 'int',
    0x04: 'float64', 0x05: 'string', 0x06: 'interned string',
    0x07: 'bytes', 0x08: 'array', 0x09: 'map', 0x0a: 'schema record'
  };

  function BoltError(message) {
    this.name = 'BoltError';
    this.message = message;
    if (Error.captureStackTrace) Error.captureStackTrace(this, BoltError);
  }
  BoltError.prototype = Object.create(Error.prototype);
  BoltError.prototype.constructor = BoltError;

  function fail(message) { throw new BoltError(message); }

  var textEncoder = typeof TextEncoder !== 'undefined' ? new TextEncoder() : null;
  var textDecoder = typeof TextDecoder !== 'undefined'
    ? new TextDecoder('utf-8', { fatal: true }) : null;

  function isWellFormedString(s) {
    for (var i = 0; i < s.length; i++) {
      var c = s.charCodeAt(i);
      if (c >= 0xd800 && c <= 0xdbff) {
        if (i + 1 >= s.length) return false;
        var d = s.charCodeAt(i + 1);
        if (d < 0xdc00 || d > 0xdfff) return false;
        i++;
      } else if (c >= 0xdc00 && c <= 0xdfff) {
        return false;
      }
    }
    return true;
  }

  function utf8Encode(s) {
    if (!isWellFormedString(s)) {
      throw new TypeError('string contains lone surrogates and is not valid Unicode');
    }
    if (textEncoder) return textEncoder.encode(s);
    // Fallback for very old engines: percent-encoding round trip.
    var bin = unescape(encodeURIComponent(s));
    var out = new Uint8Array(bin.length);
    for (var i = 0; i < bin.length; i++) out[i] = bin.charCodeAt(i);
    return out;
  }

  function utf8Decode(bytes) {
    try {
      if (textDecoder) return textDecoder.decode(bytes);
    } catch (e) {
      fail('invalid UTF-8 in string');
    }
    // Fallback decoder with validation via decodeURIComponent.
    var bin = '';
    for (var i = 0; i < bytes.length; i++) bin += String.fromCharCode(bytes[i]);
    try {
      return decodeURIComponent(escape(bin));
    } catch (e2) {
      fail('invalid UTF-8 in string');
    }
  }

  function toBytes(input) {
    if (input instanceof Uint8Array) return input;
    if (typeof ArrayBuffer !== 'undefined' && input instanceof ArrayBuffer) {
      return new Uint8Array(input);
    }
    if (typeof ArrayBuffer !== 'undefined' && ArrayBuffer.isView(input)) {
      return new Uint8Array(input.buffer, input.byteOffset, input.byteLength);
    }
    throw new TypeError('expected a Uint8Array or ArrayBuffer');
  }

  function setKey(obj, key, value) {
    // defineProperty so "__proto__" is stored as data, not a prototype.
    Object.defineProperty(obj, key, {
      value: value, enumerable: true, writable: true, configurable: true
    });
  }

  function shortLabel(s) {
    var text = JSON.stringify(s);
    if (text.length > 42) text = text.slice(0, 39) + '..."';
    return text;
  }

  /* ---------------- varints ---------------- */

  function uvarintBytes(value) { // value: BigInt >= 0
    var out = [];
    var v = value;
    do {
      var b = Number(v & 0x7fn);
      v >>= 7n;
      if (v > 0n) b |= 0x80;
      out.push(b);
    } while (v > 0n);
    return new Uint8Array(out);
  }

  function zigzagEncode(n) { // n: BigInt
    return n >= 0n ? (n << 1n) : ((-n << 1n) - 1n);
  }

  /* ---------------- touched-range tracking (random access) ---------------- */

  function mark(ctx, start, end) {
    if (ctx && end > start) ctx.ranges.push({ start: start, end: end });
  }

  function mergeRanges(ranges) {
    var sorted = ranges.slice().sort(function (a, b) {
      return a.start - b.start || a.end - b.end;
    });
    var merged = [];
    for (var i = 0; i < sorted.length; i++) {
      var r = sorted[i];
      var last = merged[merged.length - 1];
      if (last && r.start <= last.end) {
        if (r.end > last.end) last.end = r.end;
      } else {
        merged.push({ start: r.start, end: r.end });
      }
    }
    return merged;
  }

  /* ---------------- reader ---------------- */

  function makeReader(bytes, ctx) {
    return { bytes: bytes, pos: 0, dictionary: [], schemas: null, ctx: ctx || null };
  }

  function remaining(r) { return r.bytes.length - r.pos; }

  function readByte(r, what) {
    if (r.pos >= r.bytes.length) fail('truncated data: expected ' + (what || 'a byte'));
    mark(r.ctx, r.pos, r.pos + 1);
    return r.bytes[r.pos++];
  }

  function readRaw(r, n, what) {
    if (n < 0 || n > remaining(r)) fail('truncated data: expected ' + (what || n + ' bytes'));
    var start = r.pos;
    r.pos += n;
    mark(r.ctx, start, r.pos);
    return r.bytes.subarray(start, r.pos);
  }

  // Unsigned LEB128. maxBytes is 10 for lengths/counts/ids; pass Infinity
  // for the arbitrary-precision int payload. Rejects non-minimal and
  // overflowing encodings.
  function readUVarint(r, maxBytes, what) {
    var start = r.pos;
    var result = 0n;
    var shift = 0n;
    for (var i = 0; ; i++) {
      if (r.pos >= r.bytes.length) fail('truncated data: unterminated varint for ' + what);
      if (i >= maxBytes) fail('overflowing varint for ' + what);
      var b = r.bytes[r.pos++];
      if (maxBytes === 10 && i === 9 && b > 1) {
        fail('overflowing varint for ' + what);
      }
      result |= BigInt(b & 0x7f) << shift;
      shift += 7n;
      if ((b & 0x80) === 0) {
        if (i > 0 && b === 0) fail('non-minimal varint for ' + what);
        break;
      }
    }
    mark(r.ctx, start, r.pos);
    return result;
  }

  function readCount(r, what) {
    var v = readUVarint(r, 10, what);
    if (v > BigInt(Number.MAX_SAFE_INTEGER)) fail(what + ' is too large');
    return Number(v);
  }

  function readU32LE(r) {
    var b = readRaw(r, 4, 'offset table entry');
    return (b[0] | (b[1] << 8) | (b[2] << 16) | (b[3] << 24)) >>> 0;
  }

  function readStringPayload(r) {
    var len = readCount(r, 'string length');
    if (len > remaining(r)) fail('truncated data: string of ' + len + ' bytes overruns document');
    return utf8Decode(readRaw(r, len, 'string bytes'));
  }

  // Reads a value that must be a string (map key / schema field name).
  function readKeyString(r) {
    var tag = readByte(r, 'map key tag');
    if (tag === 0x05) return readStringPayload(r);
    if (tag === 0x06) {
      var id = readCount(r, 'dictionary id');
      if (id >= r.dictionary.length) fail('dictionary id ' + id + ' out of range');
      return r.dictionary[id];
    }
    fail('map key must be a string, got tag 0x' + tag.toString(16));
  }

  function parseHeader(r) {
    var bytes = r.bytes;
    if (bytes.length < 6) fail('truncated data: document shorter than the 6-byte header');
    for (var i = 0; i < 4; i++) {
      if (bytes[i] !== MAGIC[i]) fail('bad magic: not a Bolt document');
    }
    if (bytes[4] !== 1) fail('unsupported Bolt version ' + bytes[4]);
    var flags = bytes[5];
    if (flags & ~0x03) fail('unknown flag bits set: 0x' + flags.toString(16));
    r.pos = 6;
    mark(r.ctx, 0, 6);

    if (flags & 0x01) {
      var count = readCount(r, 'dictionary count');
      if (count > remaining(r)) fail('dictionary count exceeds remaining bytes');
      var dict = [];
      for (var d = 0; d < count; d++) dict.push(readStringPayload(r));
      r.dictionary = dict;
    }
    if (flags & 0x02) {
      var schemaCount = readCount(r, 'schema count');
      if (schemaCount > remaining(r)) fail('schema count exceeds remaining bytes');
      var schemas = [];
      for (var s = 0; s < schemaCount; s++) {
        var fieldCount = readCount(r, 'schema field count');
        if (fieldCount > remaining(r) / 2) {
          fail('schema field count exceeds remaining bytes');
        }
        var fields = [];
        for (var f = 0; f < fieldCount; f++) fields.push(readKeyString(r));
        schemas.push(fields);
      }
      r.schemas = schemas;
    }
  }

  /* ---------------- decoder ---------------- */

  function readOffsetTable(r, count, minEntryBytes, what) {
    // Each entry costs 4 table bytes plus at least minEntryBytes of data,
    // all inside the remaining document; this bounds allocation up front.
    if (count > remaining(r) / (4 + minEntryBytes)) {
      fail(what + ' count ' + count + ' exceeds remaining bytes');
    }
    var tableStart = r.pos;
    var offsets = new Array(count);
    for (var i = 0; i < count; i++) offsets[i] = readU32LE(r);
    var base = r.pos;
    for (var j = 0; j < count; j++) {
      if (j > 0 && offsets[j] <= offsets[j - 1]) {
        fail(what + ' offsets are not strictly increasing');
      }
      if (base + offsets[j] >= r.bytes.length) {
        fail(what + ' offset ' + offsets[j] + ' is out of bounds');
      }
    }
    return { offsets: offsets, base: base, tableStart: tableStart };
  }

  function decodeValue(r, depth) {
    if (depth > MAX_DEPTH) fail('nesting deeper than ' + MAX_DEPTH);
    var tag = readByte(r, 'value tag');
    var i, count, table, result;

    switch (tag) {
      case 0x00: return null;
      case 0x01: return false;
      case 0x02: return true;
      case 0x03: {
        var u = readUVarint(r, Infinity, 'int');
        var n = (u >> 1n) ^ (-(u & 1n));
        if (n >= BigInt(Number.MIN_SAFE_INTEGER) &&
            n <= BigInt(Number.MAX_SAFE_INTEGER)) {
          return Number(n);
        }
        return n;
      }
      case 0x04: {
        var raw = readRaw(r, 8, 'float64 payload');
        var view = new DataView(raw.buffer, raw.byteOffset, 8);
        return view.getFloat64(0, true);
      }
      case 0x05:
        return readStringPayload(r);
      case 0x06: {
        var id = readCount(r, 'dictionary id');
        if (id >= r.dictionary.length) fail('dictionary id ' + id + ' out of range');
        return r.dictionary[id];
      }
      case 0x07: {
        var len = readCount(r, 'bytes length');
        if (len > remaining(r)) fail('truncated data: bytes value overruns document');
        return new Uint8Array(readRaw(r, len, 'bytes payload'));
      }
      case 0x08: {
        count = readCount(r, 'array count');
        table = readOffsetTable(r, count, 1, 'array');
        result = new Array(count);
        for (i = 0; i < count; i++) {
          r.pos = table.base + table.offsets[i];
          result[i] = decodeValue(r, depth + 1);
          if (i + 1 < count && r.pos > table.base + table.offsets[i + 1]) {
            fail('array element ' + i + ' overruns the next element offset');
          }
        }
        if (count === 0) r.pos = table.base;
        return result;
      }
      case 0x09: {
        count = readCount(r, 'map count');
        table = readOffsetTable(r, count, 3, 'map');
        result = {};
        for (i = 0; i < count; i++) {
          r.pos = table.base + table.offsets[i];
          var key = readKeyString(r);
          var value = decodeValue(r, depth + 1);
          setKey(result, key, value); // duplicate keys: last wins
          if (i + 1 < count && r.pos > table.base + table.offsets[i + 1]) {
            fail('map entry ' + i + ' overruns the next entry offset');
          }
        }
        if (count === 0) r.pos = table.base;
        return result;
      }
      case 0x0a: {
        if (!r.schemas) fail('schema record in a document without a schema registry');
        var schemaId = readCount(r, 'schema id');
        if (schemaId >= r.schemas.length) fail('schema id ' + schemaId + ' out of range');
        var fields = r.schemas[schemaId];
        var bitmap = readRaw(r, Math.ceil(fields.length / 8), 'presence bitmap');
        if (fields.length % 8 !== 0 && bitmap.length > 0) {
          var paddingMask = 0xff << (fields.length % 8);
          if (bitmap[bitmap.length - 1] & paddingMask) {
            fail('presence bitmap has bits set beyond the schema fields');
          }
        }
        result = {};
        for (i = 0; i < fields.length; i++) {
          if (bitmap[i >> 3] & (1 << (i & 7))) {
            setKey(result, fields[i], decodeValue(r, depth + 1));
          }
        }
        return result;
      }
      default:
        fail('unknown tag 0x' + tag.toString(16));
    }
  }

  function decode(input) {
    var bytes = toBytes(input);
    var r = makeReader(bytes, null);
    parseHeader(r);
    var value = decodeValue(r, 1);
    if (r.pos !== bytes.length) {
      fail('trailing bytes after the root value (' +
        (bytes.length - r.pos) + ' extra)');
    }
    return value;
  }

  /* ---------------- skipping (for random access) ----------------
   * Advances past one value, recording only the structural bytes that had
   * to be read to find its end (tags, lengths, ids, bitmaps, and for
   * containers the last offset entry). Payload bytes jumped over are not
   * counted as touched. */

  function skipValue(r, depth) {
    if (depth > MAX_DEPTH) fail('nesting deeper than ' + MAX_DEPTH);
    var tag = readByte(r, 'value tag');
    var count, base, lastOffset, len, i;

    switch (tag) {
      case 0x00: case 0x01: case 0x02:
        return;
      case 0x03:
        readUVarint(r, Infinity, 'int');
        return;
      case 0x04:
        if (remaining(r) < 8) fail('truncated data: float64 payload');
        r.pos += 8; // payload jumped over, not read
        return;
      case 0x05: case 0x07:
        len = readCount(r, tag === 0x05 ? 'string length' : 'bytes length');
        if (len > remaining(r)) fail('truncated data: value overruns document');
        r.pos += len;
        return;
      case 0x06: {
        var id = readCount(r, 'dictionary id');
        if (id >= r.dictionary.length) fail('dictionary id ' + id + ' out of range');
        return;
      }
      case 0x08: case 0x09: {
        count = readCount(r, tag === 0x08 ? 'array count' : 'map count');
        if (count > remaining(r) / 4) fail('container count exceeds remaining bytes');
        base = r.pos + 4 * count;
        if (count === 0) { r.pos = base; return; }
        r.pos = base - 4;
        lastOffset = readU32LE(r); // only the last offset entry is read
        if (base + lastOffset >= r.bytes.length) fail('container offset out of bounds');
        r.pos = base + lastOffset;
        if (tag === 0x09) readKeyString(r);
        skipValue(r, depth + 1);
        return;
      }
      case 0x0a: {
        if (!r.schemas) fail('schema record in a document without a schema registry');
        var schemaId = readCount(r, 'schema id');
        if (schemaId >= r.schemas.length) fail('schema id ' + schemaId + ' out of range');
        var fields = r.schemas[schemaId];
        var bitmap = readRaw(r, Math.ceil(fields.length / 8), 'presence bitmap');
        for (i = 0; i < fields.length; i++) {
          if (bitmap[i >> 3] & (1 << (i & 7))) skipValue(r, depth + 1);
        }
        return;
      }
      default:
        fail('unknown tag 0x' + tag.toString(16));
    }
  }

  /* ---------------- random access ---------------- */

  function parsePath(path) {
    if (path === undefined || path === null || path === '') return [];
    if (typeof path === 'string') {
      var parts = path.split('.');
      for (var i = 0; i < parts.length; i++) {
        if (parts[i] === '') fail('invalid path "' + path + '": empty segment');
      }
      return parts;
    }
    if (Array.isArray(path)) {
      for (var j = 0; j < path.length; j++) {
        var seg = path[j];
        if (typeof seg !== 'string' &&
            !(typeof seg === 'number' && Number.isInteger(seg))) {
          throw new TypeError('path segments must be strings or integer indices');
        }
      }
      return path.slice();
    }
    throw new TypeError('path must be a dotted string or an array of segments');
  }

  function viewGetWithStats(input, path) {
    var bytes = toBytes(input);
    var segments = parsePath(path);
    if (segments.length > MAX_DEPTH) fail('nesting deeper than ' + MAX_DEPTH);
    var ctx = { ranges: [] };
    var r = makeReader(bytes, ctx);
    parseHeader(r); // header + dictionary/registry count as touched

    for (var s = 0; s < segments.length; s++) {
      var segment = segments[s];
      if (r.pos >= bytes.length) fail('truncated data at path segment "' + segment + '"');
      var tag = bytes[r.pos];
      mark(ctx, r.pos, r.pos + 1);

      if (tag === 0x08) { // array: read count + the one offset entry
        r.pos += 1;
        var count = readCount(r, 'array count');
        var index = typeof segment === 'number' ? segment
          : (/^-?\d+$/.test(segment) ? parseInt(segment, 10) : NaN);
        if (!Number.isInteger(index)) {
          fail('path segment "' + segment + '" is not an array index');
        }
        if (index < 0 || index >= count) {
          fail('array index ' + index + ' out of range (length ' + count + ')');
        }
        var base = r.pos + 4 * count;
        if (base > bytes.length) fail('truncated data: array offset table overruns document');
        r.pos = r.pos + 4 * index;
        var offset = readU32LE(r);
        if (base + offset >= bytes.length) fail('array offset out of bounds');
        r.pos = base + offset;
      } else if (tag === 0x09) { // map: scan entry keys via the offset table
        r.pos += 1;
        var mCount = readCount(r, 'map count');
        var mBase = r.pos + 4 * mCount;
        if (mBase > bytes.length) fail('truncated data: map offset table overruns document');
        var wanted = String(segment);
        var found = false;
        var prevOffset = -1;
        for (var i = 0; i < mCount; i++) {
          r.pos = mBase - 4 * mCount + 4 * i;
          var entryOffset = readU32LE(r);
          if (entryOffset <= prevOffset) fail('map offsets are not strictly increasing');
          prevOffset = entryOffset;
          if (mBase + entryOffset >= bytes.length) fail('map offset out of bounds');
          r.pos = mBase + entryOffset;
          var key = readKeyString(r);
          if (key === wanted) { found = true; break; } // r.pos is at the value
        }
        if (!found) fail('key "' + wanted + '" not found');
      } else if (tag === 0x0a) { // schema record: bitmap + skip prior fields
        if (!r.schemas) fail('schema record in a document without a schema registry');
        r.pos += 1;
        var schemaId = readCount(r, 'schema id');
        if (schemaId >= r.schemas.length) fail('schema id ' + schemaId + ' out of range');
        var fields = r.schemas[schemaId];
        var fieldIndex = fields.indexOf(String(segment));
        if (fieldIndex === -1) fail('field "' + segment + '" is not in the schema');
        var bitmap = readRaw(r, Math.ceil(fields.length / 8), 'presence bitmap');
        if (!(bitmap[fieldIndex >> 3] & (1 << (fieldIndex & 7)))) {
          fail('field "' + segment + '" is not present in this record');
        }
        for (var f = 0; f < fieldIndex; f++) {
          if (bitmap[f >> 3] & (1 << (f & 7))) skipValue(r, s + 2);
        }
      } else {
        fail('cannot traverse into a ' + (TAG_NAMES[tag] || 'unknown') +
          ' value at path segment "' + segment + '"');
      }
    }

    var value = decodeValue(r, segments.length + 1);
    var touchedRanges = mergeRanges(ctx.ranges);
    var bytesTouched = 0;
    for (var t = 0; t < touchedRanges.length; t++) {
      bytesTouched += touchedRanges[t].end - touchedRanges[t].start;
    }
    return {
      value: value,
      bytesTouched: bytesTouched,
      totalBytes: bytes.length,
      touchedRanges: touchedRanges
    };
  }

  function viewGet(input, path) {
    return viewGetWithStats(input, path).value;
  }

  /* ---------------- encoder ---------------- */

  function isPlainObject(v) {
    if (v === null || typeof v !== 'object') return false;
    var proto = Object.getPrototypeOf(v);
    return proto === Object.prototype || proto === null;
  }

  function checkEncodable(v) {
    if (v === null || typeof v === 'boolean' || typeof v === 'number' ||
        typeof v === 'bigint' || typeof v === 'string' ||
        v instanceof Uint8Array || Array.isArray(v) || isPlainObject(v)) {
      return;
    }
    throw new TypeError('unsupported type for Bolt encoding: ' +
      (v === undefined ? 'undefined' : typeof v));
  }

  // First pass: count string occurrences and remember first-occurrence
  // order (depth-first, key before value, array elements in order).
  function collectStrings(value) {
    var counts = new Map();
    var keySet = new Set();
    var firstOrder = [];

    function note(s, isKey) {
      if (!counts.has(s)) { counts.set(s, 0); firstOrder.push(s); }
      counts.set(s, counts.get(s) + 1);
      if (isKey) keySet.add(s);
    }

    function walk(v, depth, ancestors) {
      if (depth > MAX_DEPTH) fail('nesting deeper than ' + MAX_DEPTH);
      checkEncodable(v);
      var i, keys;
      if (typeof v === 'string') {
        if (!isWellFormedString(v)) {
          throw new TypeError('string contains lone surrogates and is not valid Unicode');
        }
        note(v, false);
      } else if (Array.isArray(v)) {
        if (ancestors.has(v)) throw new TypeError('cannot encode a cyclic structure');
        ancestors.add(v);
        for (i = 0; i < v.length; i++) walk(v[i], depth + 1, ancestors);
        ancestors.delete(v);
      } else if (isPlainObject(v)) {
        if (ancestors.has(v)) throw new TypeError('cannot encode a cyclic structure');
        ancestors.add(v);
        keys = Object.keys(v);
        for (i = 0; i < keys.length; i++) {
          if (!isWellFormedString(keys[i])) {
            throw new TypeError('map key contains lone surrogates');
          }
          note(keys[i], true);
          walk(v[keys[i]], depth + 1, ancestors);
        }
        ancestors.delete(v);
      }
    }

    walk(value, 1, new Set());
    var dictionary = firstOrder.filter(function (s) {
      return keySet.has(s) || counts.get(s) >= 2;
    });
    var ids = new Map();
    dictionary.forEach(function (s, i) { ids.set(s, i); });
    return { dictionary: dictionary, ids: ids };
  }

  // A chunk is { bytes, regions } with region offsets relative to the
  // chunk start. Assembling chunks shifts their regions, so the final
  // region list partitions the whole document exactly once.
  function rawChunk(bytes, kind, label) {
    return {
      bytes: bytes,
      regions: bytes.length
        ? [{ start: 0, end: bytes.length, kind: kind, label: label }]
        : []
    };
  }

  function tagChunk(tag) {
    return rawChunk(new Uint8Array([tag]), 'tag',
      'tag: ' + TAG_NAMES[tag] + ' (0x' +
      (tag < 16 ? '0' : '') + tag.toString(16) + ')');
  }

  function assemble(parts) {
    var total = 0;
    var i;
    for (i = 0; i < parts.length; i++) total += parts[i].bytes.length;
    var bytes = new Uint8Array(total);
    var regions = [];
    var pos = 0;
    for (i = 0; i < parts.length; i++) {
      bytes.set(parts[i].bytes, pos);
      for (var j = 0; j < parts[i].regions.length; j++) {
        var r = parts[i].regions[j];
        regions.push({
          start: r.start + pos, end: r.end + pos,
          kind: r.kind, label: r.label
        });
      }
      pos += parts[i].bytes.length;
    }
    return { bytes: bytes, regions: regions };
  }

  function offsetTableChunk(offsets, what) {
    var bytes = new Uint8Array(offsets.length * 4);
    var view = new DataView(bytes.buffer);
    for (var i = 0; i < offsets.length; i++) {
      if (offsets[i] > 0xffffffff) fail('document too large for u32 offsets');
      view.setUint32(i * 4, offsets[i], true);
    }
    return rawChunk(bytes, 'offset-table',
      what + ' offset table (' + offsets.length +
      ' x u32 LE, relative to after the table)');
  }

  function encodeStringChunk(s, ids) {
    if (ids.has(s)) {
      return assemble([
        tagChunk(0x06),
        rawChunk(uvarintBytes(BigInt(ids.get(s))), 'payload',
          'dictionary id ' + ids.get(s) + ' = ' + shortLabel(s))
      ]);
    }
    var utf8 = utf8Encode(s);
    return assemble([
      tagChunk(0x05),
      rawChunk(uvarintBytes(BigInt(utf8.length)), 'length',
        'string byte length ' + utf8.length),
      rawChunk(utf8, 'payload', 'string bytes ' + shortLabel(s))
    ]);
  }

  function encodeValueChunk(v, ids, depth, ancestors) {
    if (depth > MAX_DEPTH) fail('nesting deeper than ' + MAX_DEPTH);
    var i, keys, chunks, offsets, running;

    if (v === null) return tagChunk(0x00);
    if (v === false) return tagChunk(0x01);
    if (v === true) return tagChunk(0x02);

    if (typeof v === 'bigint' ||
        (typeof v === 'number' && Number.isInteger(v) && !Object.is(v, -0))) {
      var n = typeof v === 'bigint' ? v : BigInt(v);
      return assemble([
        tagChunk(0x03),
        rawChunk(uvarintBytes(zigzagEncode(n)), 'payload',
          'zigzag varint for ' + n.toString())
      ]);
    }
    if (typeof v === 'number') {
      var fbytes = new Uint8Array(8);
      new DataView(fbytes.buffer).setFloat64(0, v, true);
      return assemble([
        tagChunk(0x04),
        rawChunk(fbytes, 'payload', 'float64 LE payload for ' + String(v))
      ]);
    }
    if (typeof v === 'string') return encodeStringChunk(v, ids);

    if (v instanceof Uint8Array) {
      return assemble([
        tagChunk(0x07),
        rawChunk(uvarintBytes(BigInt(v.length)), 'length',
          'bytes length ' + v.length),
        rawChunk(new Uint8Array(v), 'payload', 'raw bytes payload')
      ]);
    }

    if (Array.isArray(v)) {
      if (ancestors.has(v)) throw new TypeError('cannot encode a cyclic structure');
      ancestors.add(v);
      chunks = [];
      offsets = [];
      running = 0;
      for (i = 0; i < v.length; i++) {
        var elem = encodeValueChunk(v[i], ids, depth + 1, ancestors);
        offsets.push(running);
        running += elem.bytes.length;
        chunks.push(elem);
      }
      ancestors.delete(v);
      return assemble([
        tagChunk(0x08),
        rawChunk(uvarintBytes(BigInt(v.length)), 'length',
          'array count ' + v.length),
        offsetTableChunk(offsets, 'array')
      ].concat(chunks));
    }

    if (isPlainObject(v)) {
      if (ancestors.has(v)) throw new TypeError('cannot encode a cyclic structure');
      ancestors.add(v);
      keys = Object.keys(v);
      chunks = [];
      offsets = [];
      running = 0;
      for (i = 0; i < keys.length; i++) {
        var entry = assemble([
          encodeStringChunk(keys[i], ids),
          encodeValueChunk(v[keys[i]], ids, depth + 1, ancestors)
        ]);
        offsets.push(running);
        running += entry.bytes.length;
        chunks.push(entry);
      }
      ancestors.delete(v);
      return assemble([
        tagChunk(0x09),
        rawChunk(uvarintBytes(BigInt(keys.length)), 'length',
          'map count ' + keys.length),
        offsetTableChunk(offsets, 'map')
      ].concat(chunks));
    }

    checkEncodable(v); // throws with a precise message
    fail('unreachable encoder state');
  }

  function encodeWithRegions(value) {
    var collected = collectStrings(value);
    var dictionary = collected.dictionary;
    var flags = dictionary.length > 0 ? 0x01 : 0x00;

    var header = new Uint8Array([0x42, 0x4f, 0x4c, 0x54, 1, flags]);
    var parts = [rawChunk(header, 'header',
      'header: "BOLT", version 1, flags 0x0' + flags.toString(16) +
      (flags & 0x01 ? ' (dictionary present)' : ' (no dictionary)'))];

    if (dictionary.length > 0) {
      parts.push(rawChunk(uvarintBytes(BigInt(dictionary.length)),
        'dictionary', 'dictionary count ' + dictionary.length));
      dictionary.forEach(function (s, i) {
        var utf8 = utf8Encode(s);
        parts.push(assemble([
          rawChunk(uvarintBytes(BigInt(utf8.length)), 'dictionary',
            'dictionary[' + i + '] byte length ' + utf8.length),
          rawChunk(utf8, 'dictionary',
            'dictionary[' + i + '] = ' + shortLabel(s))
        ]));
      });
    }

    parts.push(encodeValueChunk(value, collected.ids, 1, new Set()));
    return assemble(parts);
  }

  function encode(value) {
    return encodeWithRegions(value).bytes;
  }

  var Bolt = {
    encode: encode,
    decode: decode,
    viewGet: viewGet,
    viewGetWithStats: viewGetWithStats,
    encodeWithRegions: encodeWithRegions,
    BoltError: BoltError,
    VERSION: 1
  };

  if (typeof module !== 'undefined' && module.exports) {
    module.exports = Bolt;
  }
  global.Bolt = Bolt;
})(typeof window !== 'undefined' ? window : globalThis);
