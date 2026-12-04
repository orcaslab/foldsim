# static-trace-compact.test: the stream's words and trace records by form (kind 2: full, kind 7: batches).
#   TOOLS JSON STREAM [JSON2 STREAM2]: `WORDS <n> FULL <records> BATCHES <batches> COMPACT <records> LOST <batches
#   or full records with the lost bit>` of each stream; with two, `FEWER` when the second has fewer words.
import sys

sys.path.insert(0, sys.argv[1])
import json
import foldsim_trace as ft


def count(js, path):
    prof = json.load(open(js))['profile']
    words = ft.read_words(path)
    full = batches = compact = lost = 0
    i = 0
    while i < len(words):
        kind = words[i] >> 60
        n = ft.record_words(prof, words, i)
        if kind == 7:
            src = next(t for t in prof['traces'] if t['id'] == (words[i] >> 48) & 0xfff)
            recs, _ = ft.batch(src, words, i)
            batches += 1
            compact += len(recs)
            lost += recs[0][0]
        elif kind == 2:
            full += 1
            lost += bool(words[i] >> 27 & 1)
        i += n
    print(f'WORDS {len(words)} FULL {full} BATCHES {batches} COMPACT {compact} LOST {lost}')
    return len(words)


a = sys.argv[2:]
first = count(a[0], a[1])
if len(a) == 4 and count(a[2], a[3]) < first:
    print('FEWER')
