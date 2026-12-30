"""Local checks for the native Usenet stream (no provider, no Kodi)."""

import base64
import os
import re
import select
import socketserver
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import zlib

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(HERE)
EXE = os.path.join(ROOT, 'build', 'dist', 'tools', 'stream_test.exe')

SEG = 64 * 1024
COUNT = 400
TOTAL = SEG * COUNT
MAGIC = b'\x1a\x45\xdf\xa3'


def payload(index):
    seed = bytes((index * 37 + i * 11) & 0xFF for i in range(251))
    data = (seed * (SEG // len(seed) + 1))[:SEG]
    if index == 0:
        data = MAGIC + data[4:]
    return data


def yenc_article(data, start, total):
    lines = []
    current = bytearray()
    for value in data:
        value = (value + 42) & 0xFF
        if value in (0x00, 0x0A, 0x0D, 0x3D):
            piece = b'=' + bytes(((value + 64) & 0xFF,))
        else:
            piece = bytes((value,))
        if len(current) + len(piece) > 128:
            lines.append(bytes(current))
            current = bytearray()
        current += piece
    if current:
        lines.append(bytes(current))
    header = (b'=ybegin part=1 total=1 line=128 size=%d name=fake.mkv\r\n'
              b'=ypart begin=%d end=%d\r\n' % (total, start + 1, start + len(data)))
    body = b'\r\n'.join(lines)
    footer = (b'\r\n=yend size=%d part=1 pcrc32=%08x\r\n'
              % (len(data), zlib.crc32(data) & 0xFFFFFFFF))
    return header + body + footer


def dot_stuff(article):
    stuffed = article.replace(b'\r\n.', b'\r\n..')
    if stuffed.startswith(b'.'):
        stuffed = b'.' + stuffed
    return stuffed


class FakeNntp(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, articles, errors=None, drop_after=None, silent=False):
        self.articles = articles
        self.errors = errors or {}
        self.silent = silent
        self.batches = []
        self.batch_ids = []
        self.requests = []
        self.lock = threading.Lock()
        self.delay = 0.0
        self.delays = {}
        self.split_mid = None
        self.split_at = 0
        self.split_delay = 0.0
        self.drop_after = drop_after
        socketserver.ThreadingTCPServer.__init__(self, ('127.0.0.1', 0), Handler)

    def handle_error(self, request, client_address):
        pass


class Handler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            self.request.sendall(b'200 fake ready\r\n')
            buffer = b''
            served = 0
            while True:
                pending = hasattr(self.request, 'pending') and self.request.pending() > 0
                ready = True if pending else select.select([self.request], [], [], 5)[0]
                if not ready:
                    return
                chunk = self.request.recv(65536)
                if not chunk:
                    return
                buffer += chunk
                lines = []
                while b'\r\n' in buffer:
                    line, buffer = buffer.split(b'\r\n', 1)
                    lines.append(line.decode('latin-1'))
                deadline = time.time() + 0.03
                while time.time() < deadline:
                    pending = hasattr(self.request, 'pending') and self.request.pending() > 0
                    ready = True if pending else select.select([self.request], [], [],
                                                               0.005)[0]
                    if not ready:
                        break
                    chunk = self.request.recv(65536)
                    if not chunk:
                        break
                    buffer += chunk
                    while b'\r\n' in buffer:
                        line, buffer = buffer.split(b'\r\n', 1)
                        lines.append(line.decode('latin-1'))
                if not lines:
                    continue
                bodies = [line for line in lines if line.upper().startswith('BODY ')]
                if bodies:
                    mids = [line[5:].strip().strip('<>') for line in bodies]
                    with self.server.lock:
                        self.server.batches.append(len(bodies))
                        self.server.batch_ids.append(mids)
                    wait = self.server.delay
                    for mid in mids:
                        wait = max(wait, self.server.delays.get(mid, 0.0))
                    if wait:
                        time.sleep(wait)
                for line in lines:
                    upper = line.upper()
                    if upper.startswith('AUTHINFO USER'):
                        self.request.sendall(b'381 password required\r\n')
                    elif upper.startswith('AUTHINFO PASS'):
                        self.request.sendall(b'281 ok\r\n')
                    elif upper.startswith('BODY '):
                        if self.server.silent:
                            continue
                        mid = line[5:].strip().strip('<>')
                        with self.server.lock:
                            self.server.requests.append(mid)
                            article = self.server.articles.get(mid)
                            error = self.server.errors.get(mid)
                        if error is not None:
                            self.request.sendall(error + b'\r\n')
                        elif article is None:
                            self.request.sendall(b'430 no such article\r\n')
                        else:
                            stuffed = dot_stuff(article)
                            head = (b'222 0 ' + mid.encode('latin-1')
                                    + b' article follows\r\n')
                            if (self.server.split_mid == mid
                                    and 0 < self.server.split_at < len(stuffed)):
                                cut = self.server.split_at
                                self.request.sendall(head + stuffed[:cut])
                                time.sleep(self.server.split_delay)
                                self.request.sendall(stuffed[cut:] + b'\r\n.\r\n')
                            else:
                                self.request.sendall(head + stuffed + b'\r\n.\r\n')
                        served += 1
                        if self.server.drop_after and served >= self.server.drop_after:
                            return
                    elif upper == 'QUIT':
                        return
                    else:
                        self.request.sendall(b'500 unknown\r\n')
        except OSError:
            return


class FakeTlsNntp(FakeNntp):
    def __init__(self, articles, cert, key):
        self.context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        self.context.load_cert_chain(cert, key)
        FakeNntp.__init__(self, articles)

    def get_request(self):
        connection, address = super().get_request()
        return self.context.wrap_socket(connection, server_side=True), address


def articles_for(count, skip=()):
    found = {}
    for index in range(count):
        if index in skip:
            continue
        mid = 'a%04d@fake' % index
        found[mid] = yenc_article(payload(index), index * SEG, count * SEG)
    return found


def ids_for(count):
    return ['a%04d@fake' % index for index in range(count)]


def expected_file(count, holes=()):
    parts = []
    for index in range(count):
        parts.append(b'\x00' * SEG if index in holes else payload(index))
    return b''.join(parts)


def b64(text):
    return base64.b64encode(text.encode('ascii')).decode('ascii')


def write_plan(server_ports, ids, count, pipeline=2, connections=4, workers=4,
               total=None, length=None, hole_percent=2, hole_consecutive=4, tls=False,
               cacert=None, timeout=5):
    total = total if total is not None else count * SEG
    length = length if length is not None else total
    lines = ['tmdbm-plan 1', 'token test', 'name fake.mkv', 'container mkv',
             'length %d' % length, 'timeout %d' % timeout, 'prefetch %d' % (256 * 1024),
             'cache %d' % (8 * 1024 * 1024), 'pipeline %d' % pipeline,
             'workers %d' % workers, 'holefilling 1',
             'holepercent %g' % hole_percent, 'holeconsecutive %d' % hole_consecutive]
    if cacert:
        lines.append('cacert %s' % cacert)
    for port, backup, label, limits in server_ports:
        lines.append('server 127.0.0.1 %d %d %d %d %s %s %s'
                     % (port, 1 if tls else 0, limits, 1 if backup else 0,
                        b64('u'), b64('p'), b64(label)))
    lines.append('part 0 0 %d %d' % (length, SEG))
    lines.extend('a 0 %s' % mid for mid in ids)
    return '\n'.join(lines) + '\n'


def run_plan(plan_text, offset=None, length=None, chunk=None, timeout_seconds=120,
             side_offset=None, side_length=None, want_side=False, side_after=False,
             side_both=False, second_offset=None, second_length=None, delay_ms=None):
    folder = tempfile.mkdtemp(prefix='tmdbusenet-')
    plan_path = os.path.join(folder, 'test.plan')
    dump_path = os.path.join(folder, 'dump.bin')
    side_path = os.path.join(folder, 'side.bin')
    with open(plan_path, 'w', newline='\n') as handle:
        handle.write(plan_text)
    command = [EXE, plan_path, '--dump', dump_path]
    if offset is not None:
        command += ['--offset', str(offset)]
    if length is not None:
        command += ['--length', str(length)]
    if chunk is not None:
        command += ['--chunk', str(chunk)]
    if side_offset is not None:
        command += ['--side-offset', str(side_offset), '--side-dump', side_path]
    if side_length is not None:
        command += ['--side-length', str(side_length)]
    if side_after:
        command += ['--side-after']
    if side_both:
        command += ['--side-both']
    if second_offset is not None:
        command += ['--second-offset', str(second_offset)]
    if second_length is not None:
        command += ['--second-length', str(second_length)]
    if delay_ms is not None:
        command += ['--delay-ms', str(delay_ms)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=timeout_seconds)
    found = b''
    if os.path.exists(dump_path):
        with open(dump_path, 'rb') as handle:
            found = handle.read()
    side = b''
    if os.path.exists(side_path):
        with open(side_path, 'rb') as handle:
            side = handle.read()
    try:
        os.remove(plan_path)
        for path in (dump_path, side_path):
            if os.path.exists(path):
                os.remove(path)
        os.rmdir(folder)
    except OSError:
        pass
    return (result, found, side) if want_side else (result, found)


def check(name, condition, detail=''):
    if not condition:
        raise AssertionError('%s FAILED %s' % (name, detail))
    print('  ok  %s' % name)


def serve(server):
    threading.Thread(target=server.serve_forever, daemon=True).start()


def test_sequential():
    print('native, sequential')
    server = FakeNntp(articles_for(COUNT))
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 4)], ids_for(COUNT), COUNT)
        result, found = run_plan(plan)
        check('exit code', result.returncode == 0, result.stderr)
        expected = expected_file(COUNT)
        check('bytes intact', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('crc matches', ('crc32=%08x' % (zlib.crc32(expected) & 0xFFFFFFFF))
              in result.stdout, result.stdout)
        check('two BODYs per batch', max(server.batches) == 2, server.batches[:20])
        check('tail asked early', ids_for(COUNT)[-1] in server.requests)
        tail_id = ids_for(COUNT)[-1]
        tail_batches = [ids for ids in server.batch_ids if tail_id in ids]
        check('tail fetched alone',
              bool(tail_batches) and all(len(ids) == 1 for ids in tail_batches), tail_batches)
        check('no missing', 'missing=0' in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()


def test_stale_connections():
    print('native, stale connections')
    server = FakeNntp(articles_for(COUNT), drop_after=20)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 4)], ids_for(COUNT), COUNT)
        result, found = run_plan(plan)
        check('exit code', result.returncode == 0, result.stderr)
        expected = expected_file(COUNT)
        check('bytes intact', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('no missing', 'missing=0' in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()


def test_part_crc():
    print('native, short tail article with pcrc32 and crc32')
    count = 40
    tail = 1000
    length = (count - 1) * SEG + tail
    articles = articles_for(count - 1)
    last = payload(count - 1)[:tail]
    article = yenc_article(last, (count - 1) * SEG, length)
    whole = zlib.crc32(expected_file(count - 1) + last) & 0xFFFFFFFF
    articles['a%04d@fake' % (count - 1)] = article[:-2] + b' crc32=%08x\r\n' % whole
    server = FakeNntp(articles)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 2)],
                          ids_for(count), count, total=length, length=length)
        result, found = run_plan(plan)
        expected = expected_file(count - 1) + last
        check('tail exit code', result.returncode == 0, result.stderr)
        check('tail bytes intact', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('tail no missing', 'missing=0' in result.stdout, result.stdout)
        check('tail crc matches', ('crc32=%08x' % (zlib.crc32(expected) & 0xFFFFFFFF))
              in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()


def test_seek():
    print('native, seek')
    server = FakeNntp(articles_for(COUNT))
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 4)], ids_for(COUNT), COUNT)
        offset = 280 * SEG + 1234
        wanted = expected_file(COUNT)[offset:offset + 512 * 1024]
        result, found = run_plan(plan, offset=offset, length=len(wanted))
        check('seek exit', result.returncode == 0, result.stderr)
        check('seek bytes', found == wanted, 'len %d vs %d' % (len(found), len(wanted)))
        check('seek crc', ('crc32=%08x' % (zlib.crc32(wanted) & 0xFFFFFFFF))
              in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()


def test_side_reader():
    print('native, side reader isolated')
    server = FakeNntp(articles_for(COUNT))
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 4)], ids_for(COUNT), COUNT)
        expected = expected_file(COUNT)
        side_offset = 300 * SEG + 100
        side_length = SEG
        wanted_side = expected[side_offset:side_offset + side_length]
        wanted_main = expected[:2 * SEG]
        result, found, side = run_plan(plan, offset=0, length=len(wanted_main),
                                       side_offset=side_offset, side_length=side_length,
                                       want_side=True)
        check('side exit', result.returncode == 0, result.stderr)
        check('side bytes', side == wanted_side,
              'len %d vs %d' % (len(side), len(wanted_side)))
        check('side crc', ('side-crc32=%08x' % (zlib.crc32(wanted_side) & 0xFFFFFFFF))
              in result.stdout, result.stdout)
        check('main bytes', found == wanted_main,
              'len %d vs %d' % (len(found), len(wanted_main)))
        check('side leaves the player position', 'read jump' not in result.stderr,
              result.stderr[-400:])
    finally:
        server.shutdown()
        server.server_close()


def test_side_no_hedge():
    print('native, side reader never hedges')
    count = 400
    primary = FakeNntp(articles_for(count))
    primary.delay = 3.0
    backup = FakeNntp(articles_for(count))
    serve(primary)
    serve(backup)
    try:
        plan = write_plan([(primary.server_address[1], False, 'slow', 2),
                           (backup.server_address[1], True, 'fast', 2)],
                          ids_for(count), count, pipeline=1, workers=4)
        expected = expected_file(count)
        side_offset = 300 * SEG + 100
        side_length = 64 * 1024
        wanted_side = expected[side_offset:side_offset + side_length]
        result, _found, side = run_plan(plan, offset=0, length=2 * SEG,
                                        side_offset=side_offset,
                                        side_length=side_length, want_side=True)
        backed = set(mid for ids in backup.batch_ids for mid in ids)
        check('side hedge exit', result.returncode == 0, result.stderr)
        check('side hedge bytes', side == wanted_side, 'len %d' % len(side))
        check('side came from the primary', 'a0300@fake' in primary.requests,
              sorted(backed))
        check('side never uses the backup', 'a0300@fake' not in backed, sorted(backed))
    finally:
        for server in (primary, backup):
            server.shutdown()
            server.server_close()


def test_keep_cache():
    print('native, head and tail stay cached')
    main_length = 192 * SEG
    expected = expected_file(COUNT)
    head_article = 5
    tail_article = COUNT - 5
    for label, article, wanted in (
            ('head', head_article, expected[head_article * SEG:(head_article + 1) * SEG]),
            ('tail', tail_article, expected[tail_article * SEG:(tail_article + 1) * SEG])):
        server = FakeNntp(articles_for(COUNT))
        serve(server)
        try:
            plan = write_plan([(server.server_address[1], False, 'fake', 4)],
                              ids_for(COUNT), COUNT)
            result, found, side = run_plan(plan, offset=0, length=main_length,
                                           side_offset=article * SEG, side_length=SEG,
                                           want_side=True, side_both=True)
            output = result.stdout + result.stderr
            check(label + ' exit', result.returncode == 0, result.stderr)
            check(label + ' pins', 'cache keeps 12 head and 8 tail article(s)' in output,
                  output[-800:])
            check(label + ' main bytes', found == expected[:main_length],
                  'len %d vs %d' % (len(found), main_length))
            check(label + ' side bytes', side == wanted,
                  'len %d vs %d' % (len(side), len(wanted)))
            target = 'a%04d@fake' % article
            asked = server.requests.count(target)
            check(label + ' not refetched', asked == 1, '%s asked %d times' % (target, asked))
        finally:
            server.shutdown()
            server.server_close()


def test_missing():
    print('native, missing article')
    hole = 17
    server = FakeNntp(articles_for(40, skip=(hole,)))
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 2)], ids_for(40), 40,
                          hole_percent=0, hole_consecutive=0)
        result, found = run_plan(plan)
        expected = expected_file(40, holes=(hole,))
        check('all bytes returned', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('hole zero-filled', 'missing=1' in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()


def test_backup():
    print('native, backup provider')
    hole = 5
    primary = FakeNntp(articles_for(20, skip=(hole,)))
    backup = FakeNntp(articles_for(20))
    serve(primary)
    serve(backup)
    try:
        plan = write_plan([(primary.server_address[1], False, 'primary', 4),
                           (backup.server_address[1], True, 'backup', 1)],
                          ids_for(20), 20, workers=1)
        result, found = run_plan(plan)
        expected = expected_file(20)
        check('whole file intact', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('no article lost', 'missing=0' in result.stdout, result.stdout)
        check('primary asked first', 'a%04d@fake' % hole in primary.requests)
        check('backup asked after 430', 'a%04d@fake' % hole in backup.requests)
    finally:
        for server in (primary, backup):
            server.shutdown()
            server.server_close()


def test_pipeline_one():
    print('native, pipeline 1')
    count = 60
    server = FakeNntp(articles_for(count))
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 3)],
                          ids_for(count), count, pipeline=1, workers=3)
        result, found = run_plan(plan)
        check('serial bytes', found == expected_file(count),
              'len %d vs %d' % (len(found), count * SEG))
        check('one BODY at a time', max(server.batches) == 1, server.batches[:20])
    finally:
        server.shutdown()
        server.server_close()


def make_certificate(folder):
    cert = os.path.join(folder, 'cert.pem')
    key = os.path.join(folder, 'key.pem')
    result = subprocess.run(
        ['openssl', 'req', '-x509', '-newkey', 'rsa:2048', '-keyout', key, '-out', cert,
         '-days', '7', '-nodes', '-subj', '/CN=127.0.0.1',
         '-addext', 'subjectAltName=IP:127.0.0.1'],
        capture_output=True, text=True)
    if result.returncode != 0:
        raise SystemExit('openssl certificate generation failed: ' + result.stderr[-300:])
    return cert, key


def test_tls():
    print('native, TLS')
    folder = tempfile.mkdtemp(prefix='tmdbusenet-tls-')
    cert, key = make_certificate(folder)
    count = 30
    server = FakeTlsNntp(articles_for(count), cert, key)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'tls', 3)],
                          ids_for(count), count, tls=True, cacert=cert)
        result, found = run_plan(plan)
        check('tls exit code', result.returncode == 0, result.stderr)
        check('tls bytes intact', found == expected_file(count),
              'len %d vs %d' % (len(found), count * SEG))
        check('tls no missing', 'missing=0' in result.stdout, result.stdout)
        untrusted = write_plan([(server.server_address[1], False, 'tls', 3)],
                               ids_for(count), count, tls=True)
        rejected, _ = run_plan(untrusted)
        check('unknown CA rejected', rejected.returncode != 0, rejected.stdout)
        check('error names TLS', 'TLS' in rejected.stderr, rejected.stderr[-200:])
    finally:
        server.shutdown()
        server.server_close()
        for path in (cert, key):
            try:
                os.remove(path)
            except OSError:
                pass
        try:
            os.rmdir(folder)
        except OSError:
            pass


def test_tls_many():
    print('native, TLS with 24 parallel connections')
    folder = tempfile.mkdtemp(prefix='tmdbusenet-tlsmany-')
    cert, key = make_certificate(folder)
    count = 384
    server = FakeTlsNntp(articles_for(count), cert, key)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'tls', 24)],
                          ids_for(count), count, tls=True, cacert=cert,
                          workers=24, connections=24)
        result, found = run_plan(plan)
        check('many exit code', result.returncode == 0, result.stderr)
        check('many bytes intact', found == expected_file(count),
              'len %d vs %d' % (len(found), count * SEG))
        check('many no missing', 'missing=0' in result.stdout, result.stdout)
    finally:
        server.shutdown()
        server.server_close()
        for path in (cert, key):
            try:
                os.remove(path)
            except OSError:
                pass
        try:
            os.rmdir(folder)
        except OSError:
            pass


def test_benchmark():
    print('native, latency benchmark (30 ms per batch)')
    count = 60
    times = {}
    for pipeline in (1, 2):
        server = FakeNntp(articles_for(count))
        server.delay = 0.03
        serve(server)
        try:
            plan = write_plan([(server.server_address[1], False, 'fake', 3)],
                              ids_for(count), count, pipeline=pipeline, workers=3)
            started = time.time()
            result, found = run_plan(plan)
            times[pipeline] = time.time() - started
            check('benchmark pipeline %d bytes' % pipeline, found == expected_file(count),
                  result.stderr)
        finally:
            server.shutdown()
            server.server_close()
    print('  pipeline 1: %.2f s, pipeline 2: %.2f s (%d MB)'
          % (times[1], times[2], count * SEG // (1024 * 1024)))
    check('pipelining hides the round trip', times[2] < times[1] * 0.8, times)


def test_hedge():
    print('native, hedge to the backup provider')
    count = 2
    primary = FakeNntp(articles_for(count))
    primary.delay = 8.0
    backup = FakeNntp(articles_for(count))
    serve(primary)
    serve(backup)
    try:
        plan = write_plan([(primary.server_address[1], False, 'slow', 2),
                           (backup.server_address[1], True, 'fast', 2)],
                          ids_for(count), count, pipeline=1, workers=4)
        started = time.time()
        result, found = run_plan(plan, timeout_seconds=60)
        elapsed = time.time() - started
        check('hedge exit code', result.returncode == 0, result.stderr)
        check('hedge bytes intact', found == expected_file(count),
              'len %d vs %d' % (len(found), count * SEG))
        asked = [mid for ids in backup.batch_ids for mid in ids]
        check('hedge used the backup', 'a0000@fake' in asked, backup.batch_ids)
        check('hedge beat the slow primary', elapsed < 7.0, '%.1f s' % elapsed)
    finally:
        for server in (primary, backup):
            server.shutdown()
            server.server_close()


def test_hedge_bounded():
    print('native, hedge stays near the player')
    count = 200
    primary = FakeNntp(articles_for(count))
    primary.delay = 6.0
    backup = FakeNntp(articles_for(count))
    serve(primary)
    serve(backup)
    try:
        plan = write_plan([(primary.server_address[1], False, 'slow', 16),
                           (backup.server_address[1], True, 'fast', 16)],
                          ids_for(count), count, pipeline=2, workers=16, timeout=10)
        result, found = run_plan(plan, offset=0, length=4 * SEG, timeout_seconds=60)
        asked = set(mid for ids in backup.batch_ids for mid in ids)
        check('bounded hedge exit', result.returncode == 0, result.stderr)
        check('bounded hedge bytes', found == expected_file(count)[:4 * SEG],
              'len %d' % len(found))
        check('bounded hedge is capped', len(asked) <= 12, sorted(asked))
    finally:
        for server in (primary, backup):
            server.shutdown()
            server.server_close()


def test_silent_provider():
    print('native, silent provider times out')
    count = 2
    server = FakeNntp(articles_for(count), silent=True)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'silent', 2)],
                          ids_for(count), count, pipeline=1, workers=2, timeout=2)
        started = time.time()
        result, found = run_plan(plan, timeout_seconds=60)
        elapsed = time.time() - started
        output = result.stdout + result.stderr
        check('silent run finished', result.returncode == 0, result.stderr)
        check('silent bytes zero-filled', found == b'\x00' * (count * SEG),
              'len %d' % len(found))
        check('silent holes counted', 'missing=2' in result.stdout, result.stdout)
        check('silent timed out', 'timeout' in output.lower(), output[-400:])
        check('silent bounded time', elapsed < 30, '%.1f s' % elapsed)
    finally:
        server.shutdown()
        server.server_close()


def test_seek_cancels():
    print('native, seek cancels far in-flight batches')
    count = 400
    server = FakeNntp(articles_for(count))
    for index in range(4, 64):
        server.delays['a%04d@fake' % index] = 5.0
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 2)],
                          ids_for(count), count, pipeline=2, workers=2, timeout=10)
        expected = expected_file(count)
        second_offset = 270 * SEG + 1000
        second_length = 256 * 1024
        wanted = expected[second_offset:second_offset + second_length]
        result, found = run_plan(plan, offset=0, length=2 * SEG,
                                 second_offset=second_offset,
                                 second_length=second_length)
        output = result.stdout + result.stderr
        check('cancel exit', result.returncode == 0, result.stderr[-400:])
        check('cancel first bytes', found == expected[:2 * SEG], 'len %d' % len(found))
        check('cancel second bytes',
              ('second-bytes=%d' % second_length) in result.stdout
              and ('second-crc32=%08x' % (zlib.crc32(wanted) & 0xFFFFFFFF)) in result.stdout,
              result.stdout)
        match = re.search(r'second-seconds=([0-9.]+)', result.stdout)
        elapsed = float(match.group(1)) if match else 99.0
        check('seek cancels the slow batches', elapsed < 1.5, '%.2f s' % elapsed)
        match = re.search(r'(\d+) seek cancels', output)
        cancels = int(match.group(1)) if match else 0
        check('cancellations counted', cancels >= 1, output[-600:])
        check('target article fetched', 'a0270@fake' in server.requests)
    finally:
        server.shutdown()
        server.server_close()


def test_progressive():
    print('native, progressive first bytes before the trailer')
    count = 8
    articles = articles_for(count)
    article = articles['a0000@fake']
    body_start = article.index(b'=ypart')
    body_start = article.index(b'\r\n', body_start) + 2
    server = FakeNntp(articles)
    server.split_mid = 'a0000@fake'
    server.split_at = body_start + 36 * 1024
    server.split_delay = 2.5
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 2)],
                          ids_for(count), count, pipeline=1, workers=2, timeout=10)
        wanted = payload(0)[:32 * 1024]
        started = time.time()
        result, found = run_plan(plan, offset=0, length=len(wanted), chunk=len(wanted))
        elapsed = time.time() - started
        check('progressive exit', result.returncode == 0, result.stderr[-400:])
        check('progressive bytes', found == wanted,
              'len %d vs %d' % (len(found), len(wanted)))
        check('progressive before trailer', elapsed < 1.8, '%.2f s' % elapsed)
    finally:
        server.shutdown()
        server.server_close()


def test_multipart_unknown_size():
    print('native, unknown part size across a part boundary')
    part_count = 4
    part_len = part_count * SEG
    articles = {}
    for index in range(part_count):
        articles['a%04d@fake' % index] = yenc_article(payload(index), index * SEG, part_len)
    for index in range(part_count):
        articles['b%04d@fake' % index] = yenc_article(payload(100 + index), index * SEG,
                                                       part_len)
    server = FakeNntp(articles)
    serve(server)
    try:
        lines = ['tmdbm-plan 1', 'token test', 'name fake.rar', 'container rar',
                 'length %d' % (2 * part_len), 'timeout 5',
                 'prefetch %d' % (1024 * 1024), 'cache %d' % (8 * 1024 * 1024),
                 'pipeline 2', 'workers 2', 'holefilling 1', 'holepercent 0',
                 'holeconsecutive 0',
                 'server 127.0.0.1 %d 0 2 0 %s %s %s'
                 % (server.server_address[1], b64('u'), b64('p'), b64('fake')),
                 'part 0 0 %d 0' % part_len, 'part 1 0 %d 0' % part_len]
        lines.extend('a 0 a%04d@fake' % index for index in range(part_count))
        lines.extend('a 1 b%04d@fake' % index for index in range(part_count))
        plan = '\n'.join(lines) + '\n'
        expected = (b''.join(payload(index) for index in range(part_count))
                    + b''.join(payload(100 + index) for index in range(part_count)))
        result, found = run_plan(plan, offset=0, length=2 * part_len)
        output = result.stdout + result.stderr
        check('boundary exit', result.returncode == 0, result.stderr[-500:])
        check('boundary bytes', found == expected,
              'len %d vs %d' % (len(found), len(expected)))
        check('boundary no missing', 'missing=0' in result.stdout, result.stdout)
        check('next part head prefetched', 'part 1: head prefetch started' in output,
              output[-800:])
    finally:
        server.shutdown()
        server.server_close()


def ebml_element(element_id, data):
    id_bytes = element_id.to_bytes((element_id.bit_length() + 7) // 8, 'big')
    size = b'\x01' + len(data).to_bytes(7, 'big')
    return id_bytes + size + data


def mkv_head_payload(cues_offset):
    ebml = ebml_element(0x1A45DFA3, b'\x42\x86\x81\x01' + b'\x00' * 12)
    segment_start = len(ebml) + 4 + 8
    seek_id = ebml_element(0x53AB, (0x1C53BB6B).to_bytes(4, 'big'))
    seek_pos = ebml_element(0x53AC, (cues_offset - segment_start).to_bytes(8, 'big'))
    seek = ebml_element(0x4DBB, seek_id + seek_pos)
    seek_head = ebml_element(0x114D9B74, seek)
    cluster = ebml_element(0x1F43B675, b'\x00' * 16)
    head = ebml + ebml_element(0x18538067, seek_head + cluster)
    return head + b'\x00' * (SEG - len(head))


def test_mkv_cues_warm():
    print('native, MKV cues warmed from the head')
    count = 400
    cues_offset = 300 * SEG + 123
    head = mkv_head_payload(cues_offset)
    articles = articles_for(count)
    articles['a0000@fake'] = yenc_article(head, 0, count * SEG)
    server = FakeNntp(articles)
    serve(server)
    try:
        plan = write_plan([(server.server_address[1], False, 'fake', 4)],
                          ids_for(count), count)
        wanted = head + b''.join(payload(index) for index in range(1, 4))
        result, found = run_plan(plan, offset=0, length=len(wanted), chunk=SEG, delay_ms=100)
        output = result.stdout + result.stderr
        check('cues exit', result.returncode == 0, result.stderr[-400:])
        check('cues bytes', found == wanted, 'len %d vs %d' % (len(found), len(wanted)))
        check('cues found in the head', 'mkv index: cues at' in output, output[-900:])
        check('cues articles warmed', 'mkv index: warming 2 article(s) at part 0:300' in output,
              output[-900:])
        check('cues article asked early', 'a0300@fake' in server.requests,
              sorted(set(server.requests))[:40])
        check('second cues article asked early', 'a0301@fake' in server.requests,
              sorted(set(server.requests))[:40])
    finally:
        server.shutdown()
        server.server_close()


def aes_cbc_encrypt(data, key, iv):
    result = subprocess.run(
        ['openssl', 'enc', '-aes-%d-cbc' % (len(key) * 8), '-K', key.hex(),
         '-iv', iv.hex(), '-nopad'],
        input=data, capture_output=True)
    if result.returncode != 0:
        raise RuntimeError('openssl failed: %s' % result.stderr.decode('utf-8', 'replace'))
    return result.stdout


def crypto_plan(server_port, ids, total, length, shift, key, iv, part_size=SEG):
    lines = ['tmdbm-plan 1', 'token test', 'name fake.mkv', 'container mkv',
             'length %d' % length, 'timeout 5', 'prefetch %d' % (256 * 1024),
             'cache %d' % (8 * 1024 * 1024), 'pipeline 2', 'workers 4', 'holefilling 1',
             'holepercent 2', 'holeconsecutive 4',
             'crypto %d %s %s' % (shift, base64.b64encode(key).decode('ascii'),
                                  base64.b64encode(iv).decode('ascii')),
             'server 127.0.0.1 %d 0 4 0 %s %s %s'
             % (server_port, b64('u'), b64('p'), b64('fake')),
             'part 0 0 %d %d' % (total, part_size)]
    lines.extend('a 0 %s' % mid for mid in ids)
    return '\n'.join(lines) + '\n'


def crypto_articles(prefix, data, count):
    articles = {}
    ids = []
    for index in range(count):
        mid = '%s%04d@fake' % (prefix, index)
        ids.append(mid)
        chunk = data[index * SEG:(index + 1) * SEG]
        articles[mid] = yenc_article(chunk, index * SEG, len(data))
    return articles, ids


def test_crypto():
    print('native, encrypted archive (AES-CBC, 7z and RAR layout)')
    count = 8
    shift = 37
    plain_len = count * SEG - shift - 5
    key = bytes((index * 7 + 3) & 0xFF for index in range(32))
    iv = bytes((index * 11 + 5) & 0xFF for index in range(16))
    plain = bytes((index * 13 + 7) & 0xFF for index in range(plain_len))
    folder = bytes((index * 5 + 1) & 0xFF for index in range(shift)) + plain
    folder += b'\x00' * ((-len(folder)) % 16)
    cipher = aes_cbc_encrypt(folder, key, iv)
    assert len(cipher) == count * SEG, len(cipher)
    articles, ids = crypto_articles('c', cipher, count)
    server = FakeNntp(articles)
    serve(server)
    try:
        plan = crypto_plan(server.server_address[1], ids, len(cipher), plain_len, shift, key, iv)
        result, found = run_plan(plan, offset=0, length=plain_len)
        check('crypto exit', result.returncode == 0, result.stderr[-400:])
        check('crypto full bytes', found == plain, 'len %d vs %d' % (len(found), len(plain)))
        offset = 2 * SEG + 12345
        wanted = plain[offset:offset + 100000]
        result, found = run_plan(plan, offset=offset, length=len(wanted), chunk=7777)
        check('crypto unaligned seek exit', result.returncode == 0, result.stderr[-400:])
        check('crypto unaligned seek bytes', found == wanted,
              'len %d vs %d' % (len(found), len(wanted)))
        side_offset = 6 * SEG + 5
        side_len = 40000
        wanted_side = plain[side_offset:side_offset + side_len]
        result, found, side = run_plan(plan, offset=0, length=2 * SEG,
                                       side_offset=side_offset, side_length=side_len,
                                       want_side=True)
        check('crypto side exit', result.returncode == 0, result.stderr[-400:])
        check('crypto side bytes', side == wanted_side,
              'len %d vs %d' % (len(side), len(wanted_side)))
        check('crypto main bytes', found == plain[:2 * SEG])
    finally:
        server.shutdown()
        server.server_close()

    # RAR4 style: AES-128 key, no shift, whole blocks.
    key16 = key[:16]
    body = plain[:count * SEG]
    body += b'\x00' * ((-len(body)) % 16)
    cipher2 = aes_cbc_encrypt(body, key16, iv)
    articles2, ids2 = crypto_articles('d', cipher2, count)
    server2 = FakeNntp(articles2)
    serve(server2)
    try:
        plan2 = crypto_plan(server2.server_address[1], ids2, len(cipher2), len(body), 0, key16, iv)
        result, found = run_plan(plan2, offset=0, length=len(body))
        check('rar aes128 exit', result.returncode == 0, result.stderr[-400:])
        check('rar aes128 bytes', found == body, 'len %d vs %d' % (len(found), len(body)))
        offset = 5 * SEG + 3
        wanted = body[offset:offset + 200000]
        result, found = run_plan(plan2, offset=offset, length=len(wanted), chunk=65536)
        check('rar aes128 seek bytes', found == wanted,
              'len %d vs %d' % (len(found), len(wanted)))
    finally:
        server2.shutdown()
        server2.server_close()


def main():
    if not os.path.exists(EXE):
        raise SystemExit('build the project first: %s is missing' % EXE)
    test_sequential()
    test_stale_connections()
    test_part_crc()
    test_seek()
    test_side_reader()
    test_side_no_hedge()
    test_keep_cache()
    test_missing()
    test_backup()
    test_hedge()
    test_hedge_bounded()
    test_seek_cancels()
    test_progressive()
    test_multipart_unknown_size()
    test_mkv_cues_warm()
    test_crypto()
    test_silent_provider()
    test_pipeline_one()
    test_tls()
    test_tls_many()
    test_benchmark()
    print('ALL NATIVE TESTS PASSED')


if __name__ == '__main__':
    main()
