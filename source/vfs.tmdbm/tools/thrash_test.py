"""Slow-read thrash check: 2 MB articles, 64 MB plan cache, 20 workers.

Reproduces the Android log where the VFS kept evicting and re-fetching the
same articles (3058 MB decoded for 294 MB served). The fake provider gives
one article every 1.35 s per connection (pipeline 2, 2.7 s per batch), like
the ~1.5 MB/s per connection in the user log.
"""

import os
import re
import sys
import threading
import time
import zlib

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import engine_harness as h

SEG = 2 * 1024 * 1024
COUNT = 90
TOTAL = SEG * COUNT
MAGIC = b'\x1a\x45\xdf\xa3'
_TABLE = bytes((i + 42) & 0xFF for i in range(256))
_SPECIAL = re.compile(rb'[\x00\n\r=]')


def _escape(match):
    return b'=' + bytes(((match.group(0)[0] + 64) & 0xFF,))


def payload(index):
    seed = bytes((index * 37 + i * 11) & 0xFF for i in range(251))
    data = (seed * (SEG // len(seed) + 1))[:SEG]
    if index == 0:
        data = MAGIC + data[4:]
    return data


def yenc_article(data, start, total):
    encoded = data.translate(_TABLE)
    # Escape per line so a two-byte escape is never split across CRLF.
    lines = [_SPECIAL.sub(_escape, encoded[i:i + 127])
             for i in range(0, len(encoded), 127)]
    header = (b'=ybegin part=1 total=1 line=128 size=%d name=fake.mkv\r\n'
              b'=ypart begin=%d end=%d\r\n' % (total, start + 1, start + len(data)))
    footer = (b'\r\n=yend size=%d part=1 pcrc32=%08x\r\n'
              % (len(data), zlib.crc32(data) & 0xFFFFFFFF))
    return header + b'\r\n'.join(lines) + footer


def plan_text(port, ids, count, workers=20, pipeline=2, prefetch=32, cache=64):
    total = count * SEG
    lines = ['tmdbm-plan 1', 'token test', 'name fake.mkv', 'container mkv',
             'length %d' % total, 'timeout 10', 'prefetch %d' % (prefetch * 1024 * 1024),
             'cache %d' % (cache * 1024 * 1024), 'pipeline %d' % pipeline,
             'workers %d' % workers, 'holefilling 1', 'holepercent 0', 'holeconsecutive 0',
             'server 127.0.0.1 %d 0 %d 0 %s %s %s' % (port, workers, h.b64('u'), h.b64('p'),
                                                       h.b64('fake')),
             'part 0 0 %d %d' % (total, SEG)]
    lines.extend('a 0 %s' % mid for mid in ids)
    return '\n'.join(lines) + '\n'


def main():
    h.SEG = SEG
    h.payload = payload
    h.yenc_article = yenc_article
    ids = ['a%04d@fake' % index for index in range(COUNT)]
    print('building %d articles of %.0f MB...' % (COUNT, SEG / 1048576.0))
    articles = h.articles_for(COUNT)
    server = h.FakeNntp(articles)
    server.delay = 2.7
    h.serve(server)
    try:
        plan = plan_text(server.server_address[1], ids, COUNT)
        read_mb = 40
        started = time.time()
        result, found = h.run_plan(plan, offset=0, length=read_mb * 1024 * 1024,
                                   chunk=1024 * 1024, timeout_seconds=180, delay_ms=400)
        elapsed = time.time() - started
        output = result.stdout + result.stderr
        print(output[-1200:])
        expected = b''.join(payload(index) for index in range(COUNT))[:read_mb * 1024 * 1024]
        requests = server.requests
        duplicates = len(requests) - len(set(requests))
        unique = len(set(requests))
        print('elapsed=%.1fs read=%dMB requests=%d unique=%d duplicates=%d'
              % (elapsed, read_mb, len(requests), unique, duplicates))
        print('bytes intact:', found == expected, 'len', len(found), 'vs', len(expected))
        return 0
    finally:
        server.shutdown()
        server.server_close()


if __name__ == '__main__':
    raise SystemExit(main())
