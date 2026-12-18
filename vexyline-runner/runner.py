#!/usr/bin/env python3
"""
Vexyline command runner — lets assistants in the Vexyline app run commands on
this machine, with YOUR approval in the app for every command.

Foundation for Vexyline's agentic features. Plain HTTP on your local network
(the phone and this machine on the same Wi-Fi), Python standard library only.

SETUP (recommended: a separate, unprivileged user)
    sudo useradd -m vexy-agent            # Linux; macOS: System Settings → Users
    sudo -u vexy-agent -i
    python3 runner.py --token "$(openssl rand -hex 24)" --cwd ~ --port 8765
    (workspaces from the app sync into --workspaces, default ~/vexyline-workspaces)
  Then in the app: Settings → Providers and keys → Add a provider → Command
  runner: address http://<this machine's LAN IP>:8765, key = the token.

SAFETY
  - Refuses to start without a token; every request must carry it.
  - The app asks you to approve each command before it is sent.
  - Runs as whatever user starts it: give that user only what it needs.
  - --allow FILE: one regular expression per line; only matching commands run.
  - --readonly: a small built-in allow-list of read-only commands.
  - Output is capped, and every command times out.
  - Every command is logged here.

API
  GET  /info   → { host, user, cwd, platform, shell, readonly }
  POST /run    { "command": "...", "cwd": "...", "ws": "name", "timeout": 60 }
               → { exit, stdout, stderr, ms, truncated, cwd, output: { id, streams, … } }
               stdout/stderr are previews; output is retained on disk for
               bounded reads and literal search (ws: run inside workspace)
  GET  /output/ID                 → output metadata
  GET  /output/ID/read?stream=stdout&from=0 → bounded UTF-8 range
  GET  /output/ID/search?stream=stdout&q=text → bounded literal matches

Workspace files (the app's workspaces mirrored here, one folder each under
--workspaces; every path is confined to that folder):
  GET  /fs/manifest?ws=NAME        → { files: { path: sha256-of-base64 }, root }
  POST /fs/put    { ws, path, b64 } → { sha }
  POST /fs/delete { ws, path }      → { ok }
  POST /fs/get    { ws, paths }     → { files: { path: b64 }, big: [paths too large for JSON] }
  GET  /fs/raw?ws=NAME&path=P      → the file's bytes (any size up to --max-sync-mb)
  PUT  /fs/raw?ws=NAME&path=P      → { sha }  (the body is the file's bytes)
  POST /file/put  { files: [{ path, b64 }] } → { written, errors } (under --cwd or ~)
  POST /file/get  { paths, ws? }    → { files: { path: b64 }, errors } (under --cwd, ~ or a workspace, ≤25 MB)
  Header: X-Runner-Token: <token>
"""
import argparse, base64, getpass, hashlib, hmac, json, os, platform, re, socket, subprocess, sys, threading, time, uuid
from urllib.parse import urlparse, parse_qs
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

READONLY = [r'^(ls|pwd|whoami|uname|date|uptime|df|du|cat|head|tail|wc|grep|rg|find|stat|file|echo|env|printenv|ps|free|git (status|log|diff|show|branch))(\s|$)']

BUILD_RE = re.compile(r'(^|[;&|]\s*|\s)(cargo|rustup|npm\s+(ci|install|i)\b|pnpm\s+install|yarn(\s+install)?\b|pip3?\s+install|wasm-opt|wasm-bindgen|bevy-build|make\b|cmake|gradle|gradlew|go\s+build|docker\s+build|xcodebuild|flutter\s+build)')


def is_build(command):
    """A build or an install (cargo, npm install, wasm-opt…) — it may take minutes."""
    return bool(BUILD_RE.search(str(command or '')))


def main():
    ap = argparse.ArgumentParser(description='Vexyline command runner')
    ap.add_argument('--host', default='0.0.0.0')
    ap.add_argument('--port', type=int, default=8765)
    ap.add_argument('--token', default=os.environ.get('VEXY_RUNNER_TOKEN'))
    ap.add_argument('--cwd', default=os.getcwd())
    ap.add_argument('--timeout', type=int, default=60, help='max seconds per command')
    ap.add_argument('--build-timeout', type=int, default=1800, help='max seconds for build-class commands (cargo, npm install, wasm-opt, make…)')
    ap.add_argument('--max-output', type=int, default=20000, help='preview characters of stdout/stderr each')
    ap.add_argument('--max-output-storage', type=int, default=20 * 1024 * 1024,
                    help='maximum bytes retained per output stream')
    ap.add_argument('--output-dir', default=os.path.expanduser('~/.vexyline-runner-outputs'),
                    help='durable directory for retained command output')
    ap.add_argument('--allow', help='file of regexes; only matching commands run')
    ap.add_argument('--readonly', action='store_true', help='only a built-in list of read-only commands')
    ap.add_argument('--workspaces', default=os.path.expanduser('~/vexyline-workspaces'),
                    help='folder holding one folder per synced workspace')
    ap.add_argument('--max-sync-mb', type=int, default=512, help='largest workspace file synced with the app (built games: a .wasm can be 20+ MB)')
    ap.add_argument('--quiet', action='store_true', help="don't echo commands' output in this terminal")
    a = ap.parse_args()
    echo_lock = threading.Lock()
    if not a.token or len(a.token) < 16:
        sys.exit('Refusing to start: give --token (16+ characters) or set VEXY_RUNNER_TOKEN.')
    allow = READONLY[:] if a.readonly else []
    if a.allow:
        allow += [l.strip() for l in open(a.allow) if l.strip() and not l.startswith('#')]
    allow_re = [re.compile(p) for p in allow]
    shell = os.environ.get('SHELL') or ('cmd.exe' if os.name == 'nt' else '/bin/sh')
    output_dir = os.path.realpath(os.path.expanduser(a.output_dir))
    os.makedirs(output_dir, exist_ok=True)
    # Retention is explicit: old metadata and both stream files are removed
    # together, while a current output remains addressable after app restart.
    cutoff = time.time() - 7 * 24 * 3600
    for entry in os.listdir(output_dir):
        if not entry.endswith('.json'): continue
        path = os.path.join(output_dir, entry)
        try:
            if os.path.getmtime(path) < cutoff:
                output_id = entry[:-5]
                os.remove(path)
                for stream in ('stdout', 'stderr'):
                    try: os.remove(os.path.join(output_dir, f'{output_id}.{stream}'))
                    except FileNotFoundError: pass
        except OSError:
            pass

    def as_text(value):
        if value is None: return ''
        if isinstance(value, bytes): return value.decode('utf-8', errors='replace')
        return str(value)

    def retain_output(stdout, stderr):
        """Spool each stream to a bounded durable file and return safe metadata."""
        output_id = f'out_{uuid.uuid4().hex}'
        streams = {}
        for name, text in (('stdout', as_text(stdout)), ('stderr', as_text(stderr))):
            data = text.encode('utf-8', errors='replace')
            stored = data[:max(0, a.max_output_storage)]
            with open(os.path.join(output_dir, f'{output_id}.{name}'), 'wb') as fh:
                fh.write(stored)
            streams[name] = {
                'byteCount': len(data), 'capturedBytes': len(stored),
                'lineCount': text.count('\n') + (1 if text and not text.endswith('\n') else 0),
                'complete': len(stored) == len(data),
            }
        meta = {
            'id': output_id, 'createdAt': time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime()),
            'storageLimitBytes': a.max_output_storage, 'retentionSeconds': 7 * 24 * 3600,
            'streams': streams,
        }
        with open(os.path.join(output_dir, f'{output_id}.json'), 'w', encoding='utf-8') as fh:
            json.dump(meta, fh)
        return meta

    def read_output_meta(output_id):
        if not re.fullmatch(r'out_[0-9a-f]{32}', output_id):
            raise ValueError('bad output id')
        path = os.path.join(output_dir, f'{output_id}.json')
        if not os.path.isfile(path): raise FileNotFoundError('output not found')
        with open(path, encoding='utf-8') as fh: return json.load(fh)

    def output_read(output_id, query):
        meta = read_output_meta(output_id)
        stream = (query.get('stream') or ['stdout'])[0]
        if stream not in ('stdout', 'stderr'): raise ValueError('bad stream')
        info = meta['streams'][stream]
        start = max(0, int((query.get('from') or ['0'])[0]))
        end = min(info['capturedBytes'], start + 128 * 1024)
        with open(os.path.join(output_dir, f'{output_id}.{stream}'), 'rb') as fh:
            fh.seek(start); data = fh.read(max(0, end - start))
        return {'outputId': output_id, 'stream': stream, 'fromByte': start,
                'toByte': start + len(data), 'text': data.decode('utf-8', errors='replace'),
                'complete': info['complete'], 'capturedBytes': info['capturedBytes'],
                'byteCount': info['byteCount']}

    def output_search(output_id, query):
        meta = read_output_meta(output_id)
        stream = (query.get('stream') or ['stdout'])[0]
        needle = (query.get('q') or [''])[0]
        if stream not in ('stdout', 'stderr') or not needle: raise ValueError('stream and q are required')
        if len(needle) > 200: raise ValueError('search term too long')
        with open(os.path.join(output_dir, f'{output_id}.{stream}'), 'rb') as fh:
            text = fh.read().decode('utf-8', errors='replace')
        matches = []; at = 0
        while len(matches) < 50:
            at = text.find(needle, at)
            if at < 0: break
            before = text[max(0, at - 160):at]
            after = text[at + len(needle):at + len(needle) + 160]
            matches.append({'fromByte': len(text[:at].encode('utf-8')), 'text': before + needle + after})
            at += max(1, len(needle))
        return {'outputId': output_id, 'stream': stream, 'query': needle, 'matches': matches,
                'complete': meta['streams'][stream]['complete'], 'capturedBytes': meta['streams'][stream]['capturedBytes'],
                'byteCount': meta['streams'][stream]['byteCount']}


    IGNORE_DIRS = {'.git', 'node_modules', '__pycache__', '.venv', 'venv', 'target', 'build', 'dist', '.next', '.gradle', '.idea'}

    MAX_FILE = 5 * 1024 * 1024


    def ws_root(name):

        """The workspace's folder — its name is one plain segment."""

        name = str(name or '')

        if not re.fullmatch(r'[A-Za-z0-9._-]{1,80}', name) or name in ('.', '..'):

            raise ValueError('bad workspace name')

        root = os.path.realpath(os.path.join(a.workspaces, name))

        os.makedirs(root, exist_ok=True)

        return root


    def ws_path(name, rel):

        """A path INSIDE the workspace folder; anything escaping it is refused."""

        root = ws_root(name)

        rel = str(rel or '').replace('\\', '/')
        # Relative paths only: an absolute one is REFUSED (not silently rebased).
        if rel.startswith('/') or re.match(r'^[A-Za-z]:', rel):
            raise ValueError('absolute paths are not allowed')

        if not rel or any(part in ('..', '') for part in rel.split('/')):

            raise ValueError('bad path')

        full = os.path.realpath(os.path.join(root, rel))

        if full != root and not full.startswith(root + os.sep):

            raise ValueError('path escapes the workspace')

        return root, full


    MAX_SYNC = max(1, a.max_sync_mb) * 1024 * 1024
    CHUNK = 3 * 1024 * 1024          # a multiple of 3: base64 of the chunks = base64 of the whole
    _hash_cache = {}

    def sha_b64(data):

        # The app hashes the base64 text (it has no raw-byte SHA-256): same here.

        return hashlib.sha256(base64.b64encode(data)).hexdigest()


    def sha_b64_file(full):

        """sha_b64 of a file of any size, streamed (and remembered while size and time stay)."""

        st = os.stat(full)
        key = (full, st.st_size, st.st_mtime_ns)
        if key in _hash_cache: return _hash_cache[key]
        h = hashlib.sha256()
        with open(full, 'rb') as fh:
            while True:
                chunk = fh.read(CHUNK)
                if not chunk: break
                h.update(base64.b64encode(chunk))
        if len(_hash_cache) > 5000: _hash_cache.clear()
        _hash_cache[key] = h.hexdigest()
        return _hash_cache[key]


    def manifest(name):

        root = ws_root(name)

        files, sizes = {}, {}

        for dirpath, dirnames, filenames in os.walk(root):

            dirnames[:] = [d for d in dirnames if d not in IGNORE_DIRS and not os.path.islink(os.path.join(dirpath, d))]

            for fn in filenames:

                full = os.path.join(dirpath, fn)

                if os.path.islink(full) or fn.endswith('.vexy-tmp'): continue
                size = os.path.getsize(full)
                if size > MAX_SYNC: continue

                rel = os.path.relpath(full, root).replace(os.sep, '/')
                files[rel] = sha_b64_file(full)
                sizes[rel] = size

        # sizes: the app fetches files over MAX_FILE one by one (/fs/raw), not inside JSON.
        return {'files': files, 'sizes': sizes, 'root': root, 'maxJsonFile': MAX_FILE, 'maxSync': MAX_SYNC}


    class H(BaseHTTPRequestHandler):
        server_version = 'VexylineRunner/1'

        def _send(self, code, body):
            data = json.dumps(body).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _authorised(self):
            got = self.headers.get('X-Runner-Token', '')
            return hmac.compare_digest(got.encode(), a.token.encode())

        def log_message(self, fmt, *args):  # quieter default log
            pass

        def _fs(self, path, req):
            try:
                if path == '/fs/get':
                    out, big = {}, []
                    for rel in (req.get('paths') or [])[:500]:
                        _, full = ws_path(req.get('ws'), rel)
                        if not os.path.isfile(full): continue
                        if os.path.getsize(full) <= MAX_FILE:
                            with open(full, 'rb') as fh:
                                out[rel] = base64.b64encode(fh.read()).decode()
                        elif os.path.getsize(full) <= MAX_SYNC:
                            big.append(rel)          # too large for JSON: GET /fs/raw
                    return self._send(200, {'files': out, 'big': big})
                if a.readonly:
                    return self._send(403, {'error': 'this runner is read-only'})
                if path == '/fs/put':
                    _, full = ws_path(req.get('ws'), req.get('path'))
                    data = base64.b64decode(str(req.get('b64') or ''), validate=True)
                    if len(data) > MAX_FILE: return self._send(413, {'error': 'file too large'})
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    tmp = full + '.vexy-tmp'
                    with open(tmp, 'wb') as fh:
                        fh.write(data)
                    os.replace(tmp, full)   # atomic: never a half-written file
                    return self._send(200, {'sha': sha_b64(data)})
                if path == '/fs/delete':
                    _, full = ws_path(req.get('ws'), req.get('path'))
                    if os.path.isfile(full): os.remove(full)
                    return self._send(200, {'ok': True})
                return self._send(404, {'error': 'not found'})
            except (ValueError, base64.binascii.Error) as e:
                return self._send(400, {'error': str(e)})

        def do_GET(self):
            if not self._authorised(): return self._send(401, {'error': 'bad token'})
            url = urlparse(self.path)
            if url.path == '/fs/raw':
                try:
                    q = parse_qs(url.query)
                    _, full = ws_path((q.get('ws') or [''])[0], (q.get('path') or [''])[0])
                except ValueError as e:
                    return self._send(400, {'error': str(e)})
                if not os.path.isfile(full) or os.path.islink(full): return self._send(404, {'error': 'not found'})
                size = os.path.getsize(full)
                if size > MAX_SYNC: return self._send(413, {'error': 'file too large'})
                self.send_response(200)
                self.send_header('Content-Type', 'application/octet-stream')
                self.send_header('Content-Length', str(size))
                self.send_header('X-Sha-B64', sha_b64_file(full))
                self.end_headers()
                with open(full, 'rb') as fh:
                    while True:
                        chunk = fh.read(1024 * 1024)
                        if not chunk: break
                        self.wfile.write(chunk)
                return None
            if url.path == '/fs/manifest':
                try:
                    return self._send(200, manifest((parse_qs(url.query).get('ws') or [''])[0]))
                except ValueError as e:
                    return self._send(400, {'error': str(e)})
            m = re.fullmatch(r'/output/(out_[0-9a-f]{32})(?:/(read|search))?', url.path)
            if m:
                try:
                    output_id, action = m.group(1), m.group(2)
                    query = parse_qs(url.query)
                    if action == 'read': return self._send(200, output_read(output_id, query))
                    if action == 'search': return self._send(200, output_search(output_id, query))
                    return self._send(200, read_output_meta(output_id))
                except FileNotFoundError as e:
                    return self._send(404, {'error': str(e)})
                except (ValueError, OSError, json.JSONDecodeError) as e:
                    return self._send(400, {'error': str(e)})
            if url.path != '/info': return self._send(404, {'error': 'not found'})
            self._send(200, {'host': socket.gethostname(), 'user': getpass.getuser(), 'cwd': a.cwd,
                             'platform': f'{platform.system()} {platform.release()}', 'shell': shell,
                             'readonly': bool(a.readonly), 'allowList': bool(allow_re),
                             'workspaces': a.workspaces, 'fs': True})

        def do_PUT(self):
            """A large workspace file from the app, streamed (PUT /fs/raw?ws=&path=)."""
            if not self._authorised(): return self._send(401, {'error': 'bad token'})
            if a.readonly: return self._send(403, {'error': 'this runner is read-only'})
            url = urlparse(self.path)
            if url.path != '/fs/raw': return self._send(404, {'error': 'not found'})
            try:
                q = parse_qs(url.query)
                _, full = ws_path((q.get('ws') or [''])[0], (q.get('path') or [''])[0])
            except ValueError as e:
                return self._send(400, {'error': str(e)})
            length = int(self.headers.get('Content-Length', '0') or 0)
            if length > MAX_SYNC: return self._send(413, {'error': 'file too large'})
            os.makedirs(os.path.dirname(full), exist_ok=True)
            tmp = full + '.vexy-tmp'
            left = length
            with open(tmp, 'wb') as fh:
                while left > 0:
                    chunk = self.rfile.read(min(left, 1024 * 1024))
                    if not chunk: break
                    fh.write(chunk)
                    left -= len(chunk)
            if left:
                os.remove(tmp)
                return self._send(400, {'error': 'upload interrupted'})
            os.replace(tmp, full)
            return self._send(200, {'sha': sha_b64_file(full)})

        def do_POST(self):
            if not self._authorised(): return self._send(401, {'error': 'bad token'})
            try:
                req = json.loads(self.rfile.read(int(self.headers.get('Content-Length', '0') or 0)) or b'{}')
            except ValueError:
                return self._send(400, {'error': 'bad json'})
            if self.path.startswith('/fs/'):
                return self._fs(self.path, req)
            if self.path == '/file/put':
                # Files from the app (photos and their masks for a script):
                # under the runner folder or the home folder, 25 MB each.
                base = os.path.realpath(os.path.expanduser(a.cwd))
                roots = [base, os.path.realpath(os.path.expanduser('~'))]
                written, errors = [], {}
                for f in (req.get('files') or [])[:40]:
                    rel = str(f.get('path') or '')
                    full = os.path.realpath(os.path.join(base, os.path.expanduser(rel)))
                    if not rel or not any(full == r or full.startswith(r + os.sep) for r in roots):
                        errors[rel] = 'outside the runner folder and your home folder'; continue
                    try:
                        data = base64.b64decode(f.get('b64') or '')
                    except Exception:
                        errors[rel] = 'not base64'; continue
                    if len(data) > 25 * 1024 * 1024:
                        errors[rel] = 'larger than 25 MB'; continue
                    os.makedirs(os.path.dirname(full), exist_ok=True)
                    with open(full, 'wb') as fh:
                        fh.write(data)
                    written.append(full)
                return self._send(200, {'written': written, 'errors': errors})
            if self.path == '/file/get':
                # Files to send to the app (images, a .zip…): only under the
                # runner's working folder or a workspace, 25 MB each at most.
                # Allowed: the runner's folder, the user's home (run_command can
                # read it anyway, with approval) or the given workspace.
                base = ws_root(req['ws']) if req.get('ws') else os.path.realpath(os.path.expanduser(a.cwd))
                roots = [base] if req.get('ws') else [base, os.path.realpath(os.path.expanduser('~'))]
                out, errors = {}, {}
                for rel in (req.get('paths') or [])[:20]:
                    full = os.path.realpath(os.path.join(base, os.path.expanduser(str(rel))))
                    if not any(full == r or full.startswith(r + os.sep) for r in roots):
                        errors[rel] = 'outside the runner folder and your home folder'; continue
                    if not os.path.isfile(full):
                        errors[rel] = 'no such file'; continue
                    if os.path.getsize(full) > 25 * 1024 * 1024:
                        errors[rel] = 'larger than 25 MB'; continue
                    with open(full, 'rb') as fh:
                        out[rel] = base64.b64encode(fh.read()).decode()
                return self._send(200, {'files': out, 'errors': errors})
            if self.path != '/run': return self._send(404, {'error': 'not found'})
            cmd = str(req.get('command') or '').strip()
            if not cmd: return self._send(400, {'error': 'empty command'})
            if allow_re and not any(r.search(cmd) for r in allow_re):
                return self._send(403, {'error': 'command not allowed by this runner'})
            try:
                cwd = ws_root(req['ws']) if req.get('ws') else os.path.expanduser(str(req.get('cwd') or a.cwd))
                if req.get('ws') and req.get('cwd'):
                    cwd = ws_path(req['ws'], req['cwd'])[1]
            except ValueError as e:
                return self._send(400, {'error': str(e)})
            if not os.path.isdir(cwd): return self._send(400, {'error': f'no such directory: {cwd}'})
            # Builds and installs get a longer window than a quick command (round 38 W3):
            # `cargo install wasm-opt` died at 60 s.
            limit = a.build_timeout if is_build(req.get('command')) else a.timeout
            timeout = max(1, min(int(req.get('timeout') or limit), limit))
            # Secrets from the app, for THIS command only: environment variables
            # (names checked), never logged, and their values redacted from
            # the output before it is returned or kept.
            extra = req.get('env') or {}
            if not isinstance(extra, dict) or not all(isinstance(k, str) and re.fullmatch(r'[A-Z_][A-Z0-9_]{0,63}', k) and isinstance(v, str) for k, v in extra.items()):
                return self._send(400, {'error': 'env must map NAME → string'})
            env = dict(os.environ, **extra) if extra else None
            # Which variables are SECRETS (hidden in the output). Apps that don't
            # say (older ones) get every variable treated as a secret.
            listed = req.get('secret_names')
            secret = {k: v for k, v in extra.items() if k in listed} if isinstance(listed, list) else dict(extra)
            names = f'  [secrets: {", ".join(sorted(secret))}]' if secret else ''
            print(f'[{time.strftime("%H:%M:%S")}] {self.client_address[0]} $ {cmd}  (in {cwd}){names}', flush=True)
            t0 = time.time()
            def hide(text):
                for name, value in secret.items():
                    if len(value) >= 4:
                        text = text.replace(value, f'[secret:{name}]')
                return text
            # LIVE: the output is read as it comes and shown in this terminal
            # line by line (secrets already hidden), so you can watch what the
            # assistant runs; the app still gets the whole output at the end.
            out_parts, err_parts = [], []
            def pump(stream, sink, mark):
                for line in iter(stream.readline, ''):
                    sink.append(line)
                    if not a.quiet:
                        with echo_lock:
                            sys.stdout.write(f'  {mark} {hide(line.rstrip(chr(10)))}\n'); sys.stdout.flush()
                stream.close()
            try:
                p = subprocess.Popen(cmd, shell=True, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                     text=True, errors='replace', env=env, bufsize=1)
                threads = [threading.Thread(target=pump, args=(p.stdout, out_parts, '│'), daemon=True),
                           threading.Thread(target=pump, args=(p.stderr, err_parts, '!'), daemon=True)]
                for th in threads: th.start()
                try:
                    code = p.wait(timeout=timeout)
                except subprocess.TimeoutExpired:
                    p.kill(); p.wait()
                    code = 124
                    err_parts.append(f'timed out after {timeout}s')
                for th in threads: th.join(timeout=2)
            except OSError as e:
                code = 127
                err_parts.append(str(e))
            out = hide(''.join(out_parts)); err = hide(''.join(err_parts))
            if not a.quiet:
                print(f'  └ exit {code} · {int((time.time() - t0) * 1000)} ms', flush=True)
            cap = a.max_output
            retained = retain_output(out, err)
            self._send(200, {'exit': code, 'stdout': out[-cap:], 'stderr': err[-cap:], 'cwd': cwd,
                             'ms': int((time.time() - t0) * 1000), 'truncated': len(out) > cap or len(err) > cap,
                             'output': retained, 'env_applied': bool(extra)})

    srv = ThreadingHTTPServer((a.host, a.port), H)
    print(f'Vexyline runner on {a.host}:{srv.server_address[1]} as {getpass.getuser()} in {a.cwd}'
          + (' (read-only)' if a.readonly else '') + (' (allow-list)' if a.allow else ''), flush=True)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass

if __name__ == '__main__':
    main()
