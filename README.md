# Bolt Format

A zero-copy binary serialisation format: schema-less with inline type tags,
optional schema mode, varint/zigzag integers, a string-interning dictionary,
and random access into nested data without parsing the whole document.

Crazy Concepts "Future Stack" — small working examples of production theories:
what if the wire format itself were redesigned for how we actually read data?

Python stdlib reference implementation. Full design in
[CONTRACT.md](CONTRACT.md); RFC-style spec, benchmarks and demo land with the
slice PRs.
