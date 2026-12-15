# GooTeX VM Server Engine
# Migrated from Google Colab to E2-micro VM.
#
# Architecture:
#   - All config via environment variables
#   - Persistent flat cache per doc_id at CACHE_BASE/{doc_id}/
#   - Delta image sync via /check_cache endpoint
#   - Aux files (.aux .bbl .toc .lof) cached between compiles
#   - PDF returned as base64 in compile response
#   - Zip saved to cache, download token returned for second fetch
#   - BibMan integration for missing .bib files
#   - Auth via X-GooTeX-Credential header on every endpoint

from flask import Flask, request, jsonify, send_file
from google import genai
from functools import wraps
import os, subprocess, json, re, time, shutil, datetime, traceback, logging, tempfile, base64, secrets, gzip
import concurrent.futures
import requests as http_requests

app = Flask(__name__)
logging.getLogger('werkzeug').setLevel(logging.ERROR)

# ==========================================
# 🔐 ENVIRONMENT VARIABLE CONFIG
# ==========================================
GEMINI_API_KEY    = os.environ.get('GEMINI_API_KEY', '')
BIBMAN_SECRET     = os.environ.get('BIBMAN_CREDENTIAL', '')
GOOTEX_SECRET     = os.environ.get('GOOTEX_CREDENTIAL', '')
NGROK_SKIP_HEADER = '69420'
RCLONE_REMOTE     = os.environ.get('RCLONE_REMOTE_NAME', 'gdrive')
# Paths default to the service user's home so the server is portable across
# installs (on the reference VM, ~ resolves to /home/bibman). Override via env.
CACHE_BASE        = os.environ.get('GOOTEX_CACHE_BASE', os.path.expanduser('~/gootex_cache'))
# A compile lock older than this is treated as leftover from an interrupted run
# (the worker was killed before it could finish or release the lock). 7 minutes is
# past any real compile — the Apps Script client gives up at 6.
COMPILE_STALE_LOCK_SECONDS = 420
PROCESSING_BASE   = os.environ.get('GOOTEX_PROCESSING_BASE', os.path.expanduser('~/gootex_processing'))
# BibMan export endpoint (localhost, same host) and AI model — env-tunable.
BIBMAN_URL        = os.environ.get('BIBMAN_URL', 'http://localhost:8081/api/export/bib')
GEMINI_MODEL      = os.environ.get('GOOTEX_GEMINI_MODEL', 'gemini-2.5-flash')
# WorPT integration — sibling service on the VM loopback. Read-only key + base URL,
# both env-tunable. The key lives only in the systemd drop-in, never in a Doc/repo.
WORPT_SECRET      = os.environ.get('WORPT_READ_CREDENTIAL', '')
WORPT_URL         = os.environ.get('WORPT_URL', 'http://127.0.0.1:8083')

# In-memory token store for zip downloads: {token: {'path': ..., 'expires': ...}}
_download_tokens = {}
# Per-document compile locks — prevents simultaneous compiles of same doc
_compile_locks_mutex = __import__('threading').Lock()

def _get_lock_path(doc_id):
    return os.path.join(CACHE_BASE, doc_id, 'compile.lock')
# ==========================================
# 🤖 AI CLIENT INIT
# ==========================================
ai_client  = genai.Client(api_key=GEMINI_API_KEY, http_options={'api_version': 'v1'}) if GEMINI_API_KEY else None
ai_enabled = (ai_client is not None)

# ==========================================
# 📡 RESPONSE HEADERS
# ==========================================
@app.after_request
def add_header(response):
    response.headers['ngrok-skip-browser-warning'] = NGROK_SKIP_HEADER
    return response

# ==========================================
# 🔒 AUTH DECORATOR
# Every endpoint requires X-GooTeX-Credential
# header matching the shared secret.
# ==========================================
def gootex_auth_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if not GOOTEX_SECRET:
            # No secret configured — log warning but allow through
            # so the server works during initial setup
            print("  ⚠️  GOOTEX_CREDENTIAL not set — auth disabled!")
            return f(*args, **kwargs)
        credential = request.headers.get('X-GooTeX-Credential', '')
        if credential != GOOTEX_SECRET:
            return jsonify({'status': 'error', 'log': '🔒 Unauthorized.'}), 403
        return f(*args, **kwargs)
    return decorated

# ==========================================
# 🧬 LINEAGE CHECK (since gooTeX Core 6)
# Every gooTeX Doc carries its own Doc ID in a hidden named range (its
# "lineage"); a copy of a paper carries the paper's ID instead. The library
# checks it before the Control Panel opens and sends it with every request;
# here every task except status is refused unless the lineage is the Doc's
# own ID. Refusals are HTTP 200 with status "error" (a 403 would make the
# library report a wrong credential).
# ==========================================
DOC_ID_RE = re.compile(r'^[A-Za-z0-9_-]{20,100}$')

def lineage_refusal(data):
    """None if the request may go ahead, else (reason for the log, message for the user)."""
    doc_id  = str(data.get('doc_id') or '')
    lineage = str(data.get('lineage') or '')
    if not DOC_ID_RE.match(doc_id):
        return ('missing or malformed doc_id', '🔒 This request did not say which Doc it came from.')
    if not lineage:
        return ('no lineage (gooTeX library older than Core 6, or an unmarked Doc)',
                '🔒 gooTeX did not recognize this Doc. If the gooTeX menu shows a version below 6, update the '
                'gooTeX library (Extensions → Libraries); otherwise open the Control Panel for details.')
    if lineage != doc_id:
        return ('lineage is another Doc (a copy of another paper)',
                "🔒 gooTeX is turned off in this Doc: it is a copy of another gooTeX paper. Start new papers "
                "from your group's gooTeX template; open the Control Panel for details.")
    return None

def log_refusal(where, data, reason):
    print(f"  🔒 Refused {where} (task={data.get('task')}) for doc {str(data.get('doc_id') or '?')[:8]}...: {reason}")

# ==========================================
# 🧠 UTILITIES (unchanged from Colab version)
# ==========================================

def clean_latex(text):
    if not text: return ""
    MACROS = { r"\\apj": "ApJ", r"\\apjl": "ApJ Lett", r"\\aap": "A&A",
               r"\\mnras": "MNRAS", r"\\aj": "AJ", r"\\nat": "Nature" }
    for mac, rep in MACROS.items(): text = re.sub(mac, rep, text, flags=re.IGNORECASE)
    text = re.sub(r'\\[a-zA-Z]+\{(.*?)\}', r'\1', text)
    return text.replace('{', '').replace('}', '').strip()

def format_log_item(filename, line, type_label, source, message):
    return f"{filename}:{line}:{type_label}:{source}:{message}"

def parse_latex_log(log_text):
    parsed_items = []
    seen = set()
    lines = log_text.split('\n')
    i = 0
    while i < len(lines):
        line = lines[i].rstrip()
        match      = re.match(r"^(.*?\.[a-zA-Z0-9]+):(\d+):\s+(.*)$", line)
        match_bang = re.match(r"^! (.*)$", line)
        if match or match_bang:
            if match:
                filename, lineno, msg = match.groups()
                type_lbl = "Error"
            else:
                filename, lineno, msg, type_lbl = "Global", "0", match_bang.group(1), "Global"
            context = []
            i += 1
            while i < len(lines):
                nxt = lines[i].rstrip()
                if re.match(r"^(.*?\.[a-zA-Z0-9]+):(\d+):", nxt) or re.match(r"^! ", nxt):
                    i -= 1; break
                if not nxt.strip(): break
                context.append(nxt)
                i += 1
            full_msg = msg
            if context:
                safe_html = "<br>".join([c.replace("<", "&lt;") for c in context[:5]])
                full_msg += f"<div style='font-family:monospace; font-size:0.8em; color:#888; margin-top:3px;'>{safe_html}</div>"
            item = format_log_item(filename, lineno, type_lbl, "Compiler", full_msg)
            if item not in seen: parsed_items.append(item); seen.add(item)
        else: i += 1
    return "\n".join(parsed_items)

def flatten_latex_project(base_dir, main_content):
    def replace_input(match):
        filename = match.group(1).strip()
        if not filename.endswith('.tex'): filename += '.tex'
        path = os.path.join(base_dir, filename)
        if os.path.exists(path):
            try:
                with open(path, 'r', encoding='utf-8', errors='ignore') as f:
                    return flatten_latex_project(base_dir, f.read())
            except: pass
        return match.group(0)
    return re.sub(r'\\(?:input|include)\{([^}]+)\}', replace_input, main_content)

def get_page_count_live(work_dir, job_name):
    log_path = os.path.join(work_dir, f"{job_name}.log")
    if os.path.exists(log_path):
        try:
            with open(log_path, 'rb') as f:
                f.seek(0, 2); size = f.tell()
                f.seek(max(0, size - 30000))
                content = f.read().decode('utf-8', errors='ignore')
                match = re.search(r'(?:Output written on .*? )?\((\d+)\s+pages?', content)
                if match: return match.group(1)
        except: pass
    return "0"

def inject_metadata(tex_content, user_email, doc_name):
    now_str = datetime.datetime.now().strftime("%Y-%m-%d %H:%M UTC")
    tex_content = tex_content.replace("[INSERT-TIMESTAMP]", now_str)
    clean_user  = re.sub(r'[^a-zA-Z0-9@.]', '', str(user_email))
    clean_title = re.sub(r'[^a-zA-Z0-9 _-]', '', str(doc_name))
    meta_cmd = f"\\pdfinfo{{ /Title ({clean_title}) /Author ({clean_user}) /Creator (GooTeX v47.0) }}"
    if "\\documentclass" in tex_content:
        return tex_content.replace("\\documentclass", f"{meta_cmd}\n\\documentclass", 1)
    return f"{meta_cmd}\n{tex_content}"

def run_linter(tex_content):
    with tempfile.NamedTemporaryFile(mode='w', suffix='.tex', delete=True) as f:
        f.write(tex_content); f.flush()
        cmd = ["chktex", "-q", "-v0", "-nall", "-w1", "-w15", "-w16", "-w17",
               "-f", "%l:%d:%m\n", f.name]
        try:
            res = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            formatted = []
            for line in res.stdout.split('\n'):
                p = line.split(':')
                if len(p) >= 3:
                    formatted.append(format_log_item("Lint", p[0], "Warning", "Linter", p[2]))
            return "\n".join(formatted)
        except: return ""

def magick_compress(src_path, dst_path):
    """Compress an image with ImageMagick (quality 82, shrunk to fit 975x1350, never enlarged). The two paths go to
    magick as separate arguments, not through the shell, so any file name works and no name can run a command
    (9 Nov 2026; until then a name containing `, $( ) or " was read by the shell)."""
    subprocess.run(["magick", "convert", src_path, "-quality", "82", "-thumbnail", "975x1350>", dst_path])

def run_image_optimizer(search_root):
    tasks = []
    for root, dirs, files in os.walk(search_root):
        if "Compiled" in root: continue
        for f in files:
            if "_UNCOMPRESSED" in f: continue
            if "_NOCOMPRESS" in f: continue
            if not f.lower().endswith(('.png', '.jpg', '.jpeg', '.tif')): continue
            full_path = os.path.join(root, f)
            try:
                if os.path.getsize(full_path) > 1.5 * 1024 * 1024:
                    tasks.append((root, f, full_path))
            except: continue
    def compress_worker(task_tuple):
        root_path, filename, f_path = task_tuple
        try:
            name, ext = os.path.splitext(filename)
            backup_path = os.path.join(root_path, f"{name}_UNCOMPRESSED{ext}")
            if os.path.exists(backup_path): return None
            os.rename(f_path, backup_path)
            magick_compress(backup_path, f_path)
            return filename
        except: return None
    results = []
    if tasks:
        with concurrent.futures.ThreadPoolExecutor() as executor:
            results = list(executor.map(compress_worker, tasks))
    return len([r for r in results if r]), [r for r in results if r]

def get_used_citations_from_aux(work_dir, doc_name):
    used = set()
    aux = os.path.join(work_dir, doc_name.replace('.tex', '.aux'))
    if os.path.exists(aux):
        try:
            with open(aux, 'r') as f:
                for m in re.findall(r'\\citation\{([^}]+)\}', f.read()):
                    for k in m.split(','): used.add(k.strip())
        except: pass
    return used

# ==========================================
# 🗂️  PERSISTENT CACHE MANAGEMENT
# Cache structure (all flat, no subfolders):
#   CACHE_BASE/{doc_id}/image.png
#   CACHE_BASE/{doc_id}/paper.aux
#   CACHE_BASE/{doc_id}/cache_manifest.json
#
# cache_manifest.json tracks:
#   - per-image: filename → modified timestamp
#   - last_compiled: ISO timestamp
#   - bib_source: "user" or "bibman"
# ==========================================

# LaTeX intermediates — regenerated every compile, safe to delete. Images, the
# merged .bib, the .tex source, worpt.sty and the last .pdf are NOT in this set.
_AUX_INTERMEDIATE_EXTS = (".aux", ".toc", ".out", ".bbl", ".blg", ".fls",
                          ".log", ".lof", ".lot", ".brf", ".bcf", ".run.xml",
                          ".synctex.gz")

def _discard_aux_intermediates(cache_dir):
    """Remove the LaTeX intermediates for every job in cache_dir. Called when a
    previous compile was cut off, so a half-written .aux can't be reused by the next
    compile (which would otherwise die at \\begin{document})."""
    removed = 0
    try:
        for fn in os.listdir(cache_dir):
            if fn.endswith(_AUX_INTERMEDIATE_EXTS):
                try:
                    os.remove(os.path.join(cache_dir, fn)); removed += 1
                except OSError:
                    pass
    except OSError:
        pass
    return removed

# ── Change-tracking snapshots ───────────────────────────────────────────────
# Every successful compile saves a gzipped snapshot of the flattened .tex here, in
# the doc's cache folder. They are the material for change-marked (diff) PDFs: the
# author picks a Start (and optional Stop) from these and latexdiff compares them.
# Because a snapshot is only ever saved from a SUCCESSFUL compile, every point the
# author can pick is already known to compile.
HISTORY_DIRNAME         = "_gootex_history"
HISTORY_MAX_KEEP        = 100          # keep at least the last 100 compiles ...
HISTORY_MAX_AGE_SECONDS = 36 * 3600    # ... or anything younger than 36h — the more generous.

def _history_dir(cache_dir):
    d = os.path.join(cache_dir, HISTORY_DIRNAME)
    os.makedirs(d, exist_ok=True)
    return d

def _save_snapshot(cache_dir, flattened):
    """Save a gzipped snapshot named by timestamp, then prune. Best-effort."""
    try:
        d = _history_dir(cache_dir)
        sid = time.strftime("%Y%m%d-%H%M%S", time.localtime())
        path, n = os.path.join(d, sid + ".tex.gz"), 1
        while os.path.exists(path):          # two compiles in the same second
            path = os.path.join(d, f"{sid}-{n}.tex.gz"); n += 1
        with gzip.open(path, "wt", encoding="utf-8") as f:
            f.write(flattened)
        _prune_snapshots(d)
    except Exception as e:
        print(f"  ⚠️  snapshot save failed: {e}")

def _prune_snapshots(d):
    """Keep a snapshot if it is within the last HISTORY_MAX_KEEP files OR younger than
    HISTORY_MAX_AGE_SECONDS (the more generous); delete the rest."""
    try:
        files = sorted(f for f in os.listdir(d) if f.endswith(".tex.gz"))   # oldest first (name == timestamp)
        keep_recent = set(files[-HISTORY_MAX_KEEP:])
        now = time.time()
        for f in files:
            p = os.path.join(d, f)
            if f in keep_recent:
                continue
            try:
                if (now - os.path.getmtime(p)) < HISTORY_MAX_AGE_SECONDS:
                    continue
                os.remove(p)
            except OSError:
                pass
    except Exception as e:
        print(f"  ⚠️  snapshot prune failed: {e}")

def _list_snapshots(cache_dir):
    """[{id, ts}] newest first. ts is epoch milliseconds; the sidebar formats it in the
    author's own time zone."""
    d = os.path.join(cache_dir, HISTORY_DIRNAME)
    out = []
    try:
        for f in sorted((x for x in os.listdir(d) if x.endswith(".tex.gz")), reverse=True):
            sid = f[:-len(".tex.gz")]
            try: ts = int(os.path.getmtime(os.path.join(d, f)) * 1000)
            except OSError: ts = 0
            out.append({"id": sid, "ts": ts})
    except OSError:
        pass
    return out

def _read_snapshot(cache_dir, sid):
    """Return a snapshot's text, or None. sid is sanitized to a bare filename."""
    safe = os.path.basename(sid or "")
    p = os.path.join(cache_dir, HISTORY_DIRNAME, safe + ".tex.gz")
    if not (safe and os.path.exists(p)):
        return None
    try:
        with gzip.open(p, "rt", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None

def _build_diff_pdf(cache_dir, job_name, base_tex, cur_tex, env):
    """Best-effort change-marked PDF: latexdiff(baseline, current) -> a marked-up
    .tex, compiled to a PDF with additions/deletions shown. Returns
    (pdf_b64_or_None, status) and never raises — a failure here must never affect
    the normal compile or its PDF. Compiled under its own jobname so the real
    job's files are untouched, and its own temp files are cleaned up after."""
    diff_job = "_gootex_diff"
    diff_tex = os.path.join(cache_dir, diff_job + ".tex")
    try:
        ld = subprocess.run(["latexdiff", base_tex, cur_tex],
                            cwd=cache_dir, capture_output=True, text=True,
                            errors="replace", timeout=120)
        if ld.returncode != 0 or not (ld.stdout or "").strip():
            print(f"  ⚠️  latexdiff failed (rc={ld.returncode}): {(ld.stderr or '')[:200]}")
            return None, "failed"
        with open(diff_tex, "w", encoding="utf-8") as f:
            f.write(ld.stdout)
        cmd = ["pdflatex", "-halt-on-error", "-interaction=nonstopmode",
               f"-jobname={diff_job}", diff_tex]
        subprocess.run(cmd, cwd=cache_dir, capture_output=True, env=env, timeout=240)
        r2 = subprocess.run(cmd, cwd=cache_dir, capture_output=True, env=env, timeout=240)
        diff_pdf = os.path.join(cache_dir, diff_job + ".pdf")
        if r2.returncode == 0 and os.path.exists(diff_pdf):
            with open(diff_pdf, "rb") as f:
                return base64.b64encode(f.read()).decode("utf-8"), "ok"
        print(f"  ⚠️  diff compile failed (rc={r2.returncode})")
        return None, "failed"
    except subprocess.TimeoutExpired:
        print("  ⚠️  diff step timed out"); return None, "failed"
    except Exception as e:
        print(f"  ⚠️  diff step error: {e}"); return None, "failed"
    finally:
        for ext in (".aux", ".log", ".out", ".toc", ".tex", ".pdf", ".fls",
                    ".bbl", ".blg", ".lof", ".lot"):
            try: os.remove(os.path.join(cache_dir, diff_job + ext))
            except OSError: pass

# ==========================================
# 🎨  SHARED STYLE LIBRARY
# A group-wide set of .sty masters kept on the VM, OUTSIDE the git repo and the
# per-doc cache, so a deploy (git pull + restart) never touches them. The compile
# path does NOT read these: a project compiles against its own local copy (a Google
# Doc named <style>.sty in the project folder), which gooTeX already picks up. These
# masters are only served for "add a copy to my folder" and edited through the
# sidebar. Every save snapshots the previous version first, so a bad edit rolls back.
# A whole SUITE is supported — any number of named .sty masters live side by side.
# ==========================================
SHARED_STYLES_BASE     = os.environ.get('GOOTEX_SHARED_STYLES_BASE',
                                        os.path.expanduser('~/gootex_shared_styles'))
SHARED_STYLE_STEM_RE   = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$')  # base name, no extension
SHARED_STYLE_MAX_BYTES = 512 * 1024    # a .sty this large is almost certainly a mistake
SHARED_STYLE_SNAP_KEEP = 100           # versions kept per style; older ones are pruned
SHARED_SNAP_DIRNAME    = "_snapshots"

def _safe_style_name(raw):
    """Return a safe '<stem>.sty' filename, or None if the name is not allowed.
    Accepts a name with or without a trailing .sty; the stem must be letters, digits,
    hyphen or underscore (no paths, spaces or other dots)."""
    stem = str(raw or "").strip()
    if "/" in stem or "\\" in stem or ".." in stem:   # no path parts at all
        return None
    stem = os.path.basename(stem)
    if stem.lower().endswith(".sty"):
        stem = stem[:-4]
    if not SHARED_STYLE_STEM_RE.match(stem):
        return None
    return stem + ".sty"

def _shared_styles_dir():
    os.makedirs(SHARED_STYLES_BASE, exist_ok=True)
    return SHARED_STYLES_BASE

def _shared_snap_dir(safe_name):
    d = os.path.join(_shared_styles_dir(), SHARED_SNAP_DIRNAME, safe_name)
    os.makedirs(d, exist_ok=True)
    return d

def _list_shared_styles():
    """[{name, size, modified}] for every master .sty, newest first. modified is epoch ms."""
    out = []
    try:
        base = _shared_styles_dir()
        for fn in os.listdir(base):
            if not fn.lower().endswith(".sty"):
                continue
            p = os.path.join(base, fn)
            if not os.path.isfile(p):
                continue
            try:
                st = os.stat(p); mod = int(st.st_mtime * 1000); size = st.st_size
            except OSError:
                mod, size = 0, 0
            out.append({"name": fn, "size": size, "modified": mod})
    except OSError:
        pass
    out.sort(key=lambda s: s["modified"], reverse=True)
    return out

def _read_shared_style(raw):
    """Return a master style's text, or None if the name is bad or the file is missing."""
    safe = _safe_style_name(raw)
    if not safe:
        return None
    p = os.path.join(_shared_styles_dir(), safe)
    if not os.path.isfile(p):
        return None
    try:
        with open(p, "r", encoding="utf-8") as f:
            return f.read()
    except Exception:
        return None

def _prune_shared_snaps(d):
    """Keep only the newest SHARED_STYLE_SNAP_KEEP snapshots for one style."""
    try:
        snaps = sorted(f for f in os.listdir(d) if f.endswith(".sty.gz"))  # oldest first (name == timestamp)
        for f in snaps[:-SHARED_STYLE_SNAP_KEEP]:
            try: os.remove(os.path.join(d, f))
            except OSError: pass
    except OSError:
        pass

def _save_shared_style(raw, content):
    """Snapshot the previous version (if any), then write the new master.
    Returns (ok, message, created). 'created' is True when the style did not exist before."""
    safe = _safe_style_name(raw)
    if not safe:
        return (False, "That style name isn't allowed. Use letters, digits, hyphen or underscore.", False)
    if not isinstance(content, str):
        return (False, "No style content was provided.", False)
    if len(content.encode("utf-8")) > SHARED_STYLE_MAX_BYTES:
        return (False, f"That style file is too large (limit {SHARED_STYLE_MAX_BYTES // 1024} KB).", False)
    base = _shared_styles_dir()
    path = os.path.join(base, safe)
    existed = os.path.isfile(path)
    if existed:                                   # back up the current version before overwriting
        try:
            sid = time.strftime("%Y%m%d-%H%M%S", time.localtime())
            snap, n = os.path.join(_shared_snap_dir(safe), sid + ".sty.gz"), 1
            while os.path.exists(snap):
                snap = os.path.join(_shared_snap_dir(safe), f"{sid}-{n}.sty.gz"); n += 1
            with open(path, "r", encoding="utf-8") as src, gzip.open(snap, "wt", encoding="utf-8") as dst:
                dst.write(src.read())
            _prune_shared_snaps(_shared_snap_dir(safe))
        except Exception as e:
            print(f"  ⚠️  shared-style snapshot failed for {safe}: {e}")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)
    except Exception as e:
        return (False, f"Could not save the style file: {e}", False)
    verb = "created" if not existed else "updated"
    print(f"  🎨  Shared style {verb}: {safe} ({len(content)} chars)")
    return (True, f"'{safe}' {verb}.", not existed)

def _delete_shared_style(raw):
    """Permanently remove a master and its version history. Returns (ok, message).
    Existing project copies are untouched — they live in each project folder, not here."""
    safe = _safe_style_name(raw)
    if not safe:
        return (False, "That style name isn't allowed.")
    base = _shared_styles_dir()
    path = os.path.join(base, safe)
    if not os.path.isfile(path):
        return (False, "That shared style file was not found.")
    try:
        os.remove(path)
    except Exception as e:
        return (False, f"Could not delete the style file: {e}")
    snapdir = os.path.join(base, SHARED_SNAP_DIRNAME, safe)   # drop its version history too
    if os.path.isdir(snapdir):
        try: shutil.rmtree(snapdir)
        except Exception as e: print(f"  ⚠️  could not remove snapshots for {safe}: {e}")
    print(f"  🗑️  Shared style deleted: {safe}")
    return (True, f"'{safe}' deleted.")

def _rename_shared_style(raw_old, raw_new):
    """Rename a master, carrying its version history along. Refuses to overwrite an
    existing name. Returns (ok, message, new_name)."""
    src = _safe_style_name(raw_old)
    dst = _safe_style_name(raw_new)
    if not src or not dst:
        return (False, "That style name isn't allowed. Use letters, digits, hyphen or underscore.", None)
    base = _shared_styles_dir()
    src_path = os.path.join(base, src)
    dst_path = os.path.join(base, dst)
    if not os.path.isfile(src_path):
        return (False, "That shared style file was not found.", None)
    if src == dst:
        return (False, f"'{dst}' is already its name.", None)
    if os.path.isfile(dst_path):
        return (False, f"'{dst}' already exists — rename refused so it isn't overwritten.", None)
    try:
        os.rename(src_path, dst_path)
    except Exception as e:
        return (False, f"Could not rename the style file: {e}", None)
    src_snap = os.path.join(base, SHARED_SNAP_DIRNAME, src)   # carry the version history across
    dst_snap = os.path.join(base, SHARED_SNAP_DIRNAME, dst)
    if os.path.isdir(src_snap) and not os.path.exists(dst_snap):
        try: os.rename(src_snap, dst_snap)
        except Exception as e: print(f"  ⚠️  could not move snapshots {src}→{dst}: {e}")
    print(f"  ✏️  Shared style renamed: {src} → {dst}")
    return (True, f"Renamed to '{dst}'.", dst)

def get_cache_dir(doc_id):
    """Returns the cache directory for a doc_id, creating it if needed."""
    cache_dir = os.path.join(CACHE_BASE, doc_id)
    os.makedirs(cache_dir, exist_ok=True)
    return cache_dir

def load_cache_manifest(doc_id):
    """Loads the cache manifest for a doc_id. Returns empty dict if not found."""
    manifest_path = os.path.join(CACHE_BASE, doc_id, 'cache_manifest.json')
    if os.path.exists(manifest_path):
        try:
            with open(manifest_path, 'r') as f:
                return json.load(f)
        except: pass
    return {}

def save_cache_manifest(doc_id, manifest):
    """Saves the cache manifest for a doc_id."""
    cache_dir = get_cache_dir(doc_id)
    manifest_path = os.path.join(cache_dir, 'cache_manifest.json')
    with open(manifest_path, 'w') as f:
        json.dump(manifest, f, indent=2)

def flatten_image_path(raw_path):
    """Strips any directory prefix from an image path, returning bare filename.
    e.g. 'figures/galaxy.png' → 'galaxy.png'
    """
    return os.path.basename(raw_path.strip())

# Strip the on-screen "launch banner" so it never reaches LaTeX. Everything from a
# line matching  %gootex-banner-start  through  %gootex-banner-end  (inclusive) is
# removed. The banner lets the author keep launch instructions + a logo visible at
# the top of the body in pageless view (where headers/watermarks vanish) without
# that text compiling into the PDF. Both sentinels are LaTeX comments, so even if
# this strip is somehow skipped the markers themselves are harmless.
_GOOTEX_BANNER_RE = re.compile(
    r'(?ims)^[ \t]*%+[ \t]*gootex-banner-start\b.*?^[ \t]*%+[ \t]*gootex-banner-end\b[^\n]*\n?')
def strip_gootex_banner(text):
    if not text:
        return text
    return _GOOTEX_BANNER_RE.sub('', text)

def flatten_tex_image_paths(tex_content):
    """Rewrites all image paths in tex source to bare filenames.
    Finds any {filename.ext} where ext is a known image extension.
    Works for all image commands including \\begin{overpic}[complex options]{path}.
    """
    IMAGE_EXTS = r'(?:png|pdf|jpg|jpeg|eps|ps|tif|tiff|svg)'
    pattern    = r'\{([^{}]*\.(' + IMAGE_EXTS + r'))\}'

    def replacer(m):
        return '{' + flatten_image_path(m.group(1)) + '}'

    return re.sub(pattern, replacer, tex_content, flags=re.IGNORECASE)

# ==========================================
# 📚  BIBMAN INTEGRATION
#
# Two scenarios:
# 1. \bibliography{bibman:LibraryName.bib} in tex:
#    Strip prefix, write empty .bib for first pass,
#    fetch real entries from BibMan after .aux exists.
# 2. No .bib at all in payload:
#    Same flow but no library name known upfront.
# ==========================================

BIBMAN_PREFIX = 'bibman:'

def extract_bibman_library(tex_content):
    """
    Find \\bibliography{...} and, among its comma-separated names, return the one
    carrying the bibman: prefix (prefix and optional .bib stripped). Any other names
    are local .bib files, merged in server-side (see merge_local_bib).
    Returns the library name, or None when there is no bibman: entry.
    Examples: '\\bibliography{bibman:Extragalactic.bib}'          -> 'Extragalactic'
              '\\bibliography{bibman:Extragalactic.bib, test.bib}' -> 'Extragalactic'
    """
    m = re.search(r'\\bibliography\{([^}]*)\}', tex_content or "")
    if m:
        for tok in m.group(1).split(","):
            tok = tok.strip()
            if tok.lower().startswith(BIBMAN_PREFIX):
                name = tok[len(BIBMAN_PREFIX):].strip()
                if name.lower().endswith(".bib"): name = name[:-4].strip()
                print(f"  🔍 extract_bibman_library: found={name}")
                return name
    print("  🔍 extract_bibman_library: NOT FOUND — no bibman: prefix in \\bibliography{}")
    return None

def strip_bibman_prefix(tex_content):
    """
    Rewrite \\bibliography{bibman:Lib[.bib][, local1, ...]} to \\bibliography{Lib} so
    pdflatex/bibtex read the single merged library .bib. Non-bibman names are dropped
    from the command on purpose: their entries are merged into the library .bib
    server-side (merge_local_bib), and leaving them in would make bibtex read the raw
    local file too and emit duplicate-entry warnings. A \\bibliography{} with no
    bibman: entry (a plain local bibliography — Case B) is left unchanged.
    """
    def _repl(m):
        for tok in m.group(1).split(","):
            tok = tok.strip()
            if tok.lower().startswith(BIBMAN_PREFIX):
                name = tok[len(BIBMAN_PREFIX):].strip()
                if name.lower().endswith(".bib"): name = name[:-4].strip()
                return "\\bibliography{" + name + "}"
        return m.group(0)
    result = re.sub(r'\\bibliography\{([^}]*)\}', _repl, tex_content or "")
    if result != tex_content:
        print("  🔍 strip_bibman_prefix: bibman: prefix stripped (local .bib names folded via merge)")
    return result

def fetch_bib_from_bibman(bibkeys, library=None):
    """
    Calls BibMan POST /api/export/bib directly on gunicorn port 8081.
    Note: NO /bibman prefix — nginx strips that, but we call gunicorn directly.
    Returns (bib_content_string, missing_keys_list) or (None, []) on error.
    Endpoint is the module-level BIBMAN_URL (env-tunable).
    """
    if not bibkeys: return None, []
    if not BIBMAN_SECRET:
        print("  ⚠️  BIBMAN_CREDENTIAL not set — skipping BibMan.")
        return None, []
    payload = {"bibkeys": sorted(bibkeys)}
    if library: payload["library"] = library
    print(f"  🔍 fetch_bib_from_bibman: calling {BIBMAN_URL}")
    print(f"  🔍 payload: keys={sorted(bibkeys)}, library={library}")
    print(f"  🔍 credential set: {bool(BIBMAN_SECRET)} (len={len(BIBMAN_SECRET)})")
    try:
        resp = http_requests.post(
            BIBMAN_URL,
            json=payload,
            headers={"X-BibMan-Credential": BIBMAN_SECRET},
            timeout=15
        )
        print(f"  🔍 BibMan HTTP status: {resp.status_code}")
        if resp.status_code != 200:
            print(f"  🔍 BibMan response body: {resp.text[:200]}")
            print(f"  ⚠️  BibMan returned HTTP {resp.status_code}")
            return None, []
        data        = resp.json()
        bib_content = data.get("bibtex", "")
        missing     = data.get("missing", [])
        found       = data.get("found", 0)
        print(f"  🔍 BibMan response: found={found}, missing={missing}, bibtex_len={len(bib_content)}")
        if missing: print(f"  ⚠️  BibMan: {found} found, {len(missing)} not found: {missing}")
        else:       print(f"  ✅  BibMan: {found} entries retrieved.")
        return (bib_content if bib_content else None), missing
    except http_requests.exceptions.ConnectionError as e:
        print(f"  ⚠️  BibMan connection error: {e}")
        return None, []
    except Exception as e:
        print(f"  ⚠️  BibMan error: {e}")
        return None, []

def apply_bibman_bib(cache_dir, file_name, job_name, library_name):
    """
    Called after first pdflatex pass produces .aux file.
    Extracts cited keys, calls BibMan, writes real .bib file.
    The .bib filename matches the stripped \\bibliography{} command.
    Returns list of missing keys as warnings.
    """
    print(f"  🔍 apply_bibman_bib: cache_dir={cache_dir}, job={job_name}, library={library_name}")
    aux_path = os.path.join(cache_dir, job_name + ".aux")
    print(f"  🔍 .aux file exists: {os.path.exists(aux_path)}")

    cited_keys = get_used_citations_from_aux(cache_dir, file_name)
    print(f"  🔍 cited_keys from .aux: {sorted(cited_keys) if cited_keys else 'NONE'}")
    if not cited_keys:
        print("  ⚠️  No citations found in .aux file — check \\cite{} commands in tex source.")
        return []

    print(f"  ℹ️  Fetching {len(cited_keys)} cited keys from BibMan "
          f"(library: {library_name or 'default'})...")
    bib_content, missing = fetch_bib_from_bibman(cited_keys, library_name)

    if not bib_content:
        print("  ⚠️  BibMan returned no content — bibliography will be empty.")
        return list(cited_keys)

    # Filename matches what \\bibliography{} points to after prefix strip
    bib_name = (library_name or job_name) + ".bib"
    bib_path = os.path.join(cache_dir, bib_name)
    with open(bib_path, "w", encoding="utf-8") as f:
        f.write(bib_content)
    print(f"  ✅  Wrote {bib_name} ({os.path.getsize(bib_path)} bytes, "
          f"{len(cited_keys) - len(missing)}/{len(cited_keys)} keys found).")

    # Verify the file is readable
    print(f"  🔍 .bib file exists after write: {os.path.exists(bib_path)}")
    return missing

def _split_bib_entries(text):
    """Brace-match BibTeX text into top-level entries (A5 merge helper). Returns
    (entries, skipped): entries = [{kind, key, raw}] with key=None for
    @string/@preamble/@comment; skipped = count of @-entries whose braces did not balance."""
    text = text or ""; n = len(text); out, skipped, i = [], 0, 0
    while True:
        at = text.find("@", i)
        if at < 0: break
        j = at + 1
        while j < n and text[j].isalpha(): j += 1
        kind = text[at + 1:j].lower()
        while j < n and text[j] in " \t\r\n": j += 1
        if j >= n or text[j] != "{":                      # only brace-delimited entries
            i = at + 1; continue
        depth, k = 0, j
        while k < n:
            if   text[k] == "{": depth += 1
            elif text[k] == "}":
                depth -= 1
                if depth == 0: break
            k += 1
        if depth != 0: skipped += 1; break                # unbalanced → drop the rest
        raw = text[at:k + 1]
        key = None if kind in ("string", "preamble", "comment") else text[j + 1:k].split(",", 1)[0].strip()
        out.append({"kind": kind, "key": key, "raw": raw})
        i = k + 1
    return out, skipped

def merge_local_bib(cache_dir, library_bib_name, bibman_text, cited_keys, missing_keys):
    """A5: fold uploaded local .bib entries into the BibMan bibliography as a FALLBACK.
    BibMan always wins on a duplicate key (case-insensitive). @string/@preamble are carried
    through; @comment, duplicate-local, and malformed entries are dropped with a quiet note.
    Returns (merged_text, adjusted_missing, notes). notes are quiet (journal only)."""
    notes, local_files = [], []
    for fn in sorted(os.listdir(cache_dir)):
        if not fn.lower().endswith(".bib") or fn == library_bib_name or "_bibman" in fn: continue
        try:
            with open(os.path.join(cache_dir, fn), encoding="utf-8", errors="replace") as f:
                local_files.append((fn, f.read()))
        except Exception as e:
            notes.append(f"{fn}: could not read ({e})")
    if not local_files:
        return bibman_text, missing_keys, notes
    supplied = {(k or "").lower() for k in (set(cited_keys) - set(missing_keys))}
    extras, seen, skipped_total = [], set(), 0
    for fn, text in local_files:
        ents, skipped = _split_bib_entries(text); skipped_total += skipped
        for e in ents:
            if e["kind"] in ("string", "preamble"): extras.append(e["raw"]); continue
            if e["kind"] == "comment": continue
            lc = (e["key"] or "").lower()
            if not lc: continue
            if lc in supplied: notes.append(f"'{e['key']}': BibMan entry used, local copy ignored"); continue
            if lc in seen:     notes.append(f"'{e['key']}': duplicate in local .bib, first kept"); continue
            seen.add(lc); extras.append(e["raw"])
    if skipped_total: notes.append(f"{skipped_total} malformed local entr{'y' if skipped_total == 1 else 'ies'} skipped")
    if not extras:
        return bibman_text, missing_keys, notes
    merged = (bibman_text or "").rstrip() + \
        "\n\n% ---- local .bib fallback entries (BibMan wins on duplicate keys) ----\n" + \
        "\n\n".join(extras) + "\n"
    adjusted = [k for k in missing_keys if k.lower() not in seen]
    covered  = [k for k in missing_keys if k.lower() in seen]
    if covered: notes.append(f"{len(covered)} cited key(s) filled from local .bib: {', '.join(sorted(covered))}")
    return merged, adjusted, notes


# ==========================================
# 📐  WORPT INTEGRATION
#
# A document names its WorPT work plan with a one-line marker in the source:
#     % worpt: <12-char ID>
# On any task that compiles (compile/draft/wordcount/zip) the server fetches all of
# the plan's files (worpt.sty plus one .tex per table) from WorPT on the VM loopback
# and writes them into cache_dir BEFORE pdflatex runs, so \usepackage{worpt} and
# \input{<table>} resolve. A digest (fingerprint) lets us skip rewriting unchanged
# files. WorPT's "checks" (plan problems) and any error / offline condition are
# surfaced in the compile log. The read-only key is used here only; it never
# reaches a Doc or pdflatex's view beyond the normal process env.
# ==========================================

WORPT_ID_RE         = re.compile(r'^[ \t]*%+[ \t]*worpt:[ \t]*([A-Za-z0-9_-]{12})[ \t]*$', re.MULTILINE)
WORPT_MARKER_RE     = re.compile(r'^[ \t]*%+[ \t]*worpt:', re.MULTILINE)

def extract_worpt_id(tex_content):
    """Returns (work_plan_id, marker_malformed).
    - ('<12-char id>', False) when a valid '% worpt: <ID>' marker is found.
    - (None, True)  when a '% worpt:' marker is present but the ID is malformed.
    - (None, False) when there is no marker at all (document doesn't use WorPT)."""
    txt = tex_content or ""
    m = WORPT_ID_RE.search(txt)
    if m:
        return m.group(1), False
    return None, bool(WORPT_MARKER_RE.search(txt))

def fetch_worpt_tables(work_plan_id):
    """Calls WorPT GET /api/proposals/<ID>/tables?files=1 on the VM loopback.
    Returns ('ok', files_dict, digest, checks) | ('error', code, message)
            | ('down', reason)."""
    if not WORPT_SECRET:
        return ('down', 'WORPT_READ_CREDENTIAL not set')
    url = f"{WORPT_URL}/api/proposals/{work_plan_id}/tables?files=1"
    print(f"  🔍 fetch_worpt_tables: GET {url}")
    try:
        resp = http_requests.get(url, headers={"X-WorPT-Credential": WORPT_SECRET}, timeout=15)
    except http_requests.exceptions.RequestException as e:
        print(f"  ⚠️  WorPT unreachable: {e}")
        return ('down', str(e))
    try:
        data = resp.json()
    except Exception as e:
        return ('error', 'internal', f'WorPT sent a non-JSON reply (HTTP {resp.status_code}): {e}')
    if data.get("status") == "ok":
        files  = data.get("files", {}) or {}
        digest = data.get("digest", "") or ""
        checks = data.get("checks", []) or []
        print(f"  ✅  WorPT: {len(files)} files, digest {digest[:8]}…, {len(checks)} checks")
        return ('ok', files, digest, checks)
    code = data.get("code", "unknown"); msg = data.get("message", "")
    print(f"  ⚠️  WorPT error: code={code} msg={msg}")
    return ('error', code, msg)

def _worpt_clear_cached_files(cache_dir, cached):
    """Remove the previously written WorPT files (names recorded in the manifest).
    Used when the Doc now names a DIFFERENT plan and we cannot fetch the new one,
    so the old plan's files can never masquerade as the current plan's."""
    for n in (cached.get("files", []) or []):
        p = os.path.join(cache_dir, os.path.basename(n))
        try:
            if os.path.exists(p): os.remove(p)
        except Exception as e:
            print(f"  ⚠️  WorPT: could not remove stale {n}: {e}")

def apply_worpt_tables(cache_dir, doc_id, work_plan_id, manifest, marker_malformed=False):
    """Fetch the work plan's files, write them into cache_dir (digest-gated),
    update manifest['worpt'], and return formatted log items (checks / errors /
    offline warnings) to append to the compile log. Never lets a different plan's
    cached files stand in for the one the Doc now names."""
    log_items = []

    # Malformed marker — warn, fetch nothing (R1).
    if marker_malformed or not work_plan_id:
        log_items.append(format_log_item("WorPT", "0", "Warning", "WorPT",
            "A '% worpt:' line is present but its work-plan ID looks malformed "
            "(expected 12 characters: letters, digits, - or _). WorPT tables were not fetched."))
        return log_items

    cached = manifest.get("worpt", {}) if isinstance(manifest, dict) else {}
    id_changed = bool(cached.get("id")) and cached.get("id") != work_plan_id

    kind, *rest = fetch_worpt_tables(work_plan_id)

    if kind == 'ok':
        files, digest, checks = rest
        have_all  = bool(files) and all(
            os.path.exists(os.path.join(cache_dir, os.path.basename(n))) for n in files)
        unchanged = (cached.get("id") == work_plan_id and cached.get("digest") == digest and have_all)
        if not unchanged:
            for name, content in files.items():
                safe = os.path.basename(name)
                with open(os.path.join(cache_dir, safe), "w", encoding="utf-8") as f:
                    f.write(content if isinstance(content, str) else str(content))
            manifest["worpt"] = {"id": work_plan_id, "digest": digest,
                                 "files": sorted(os.path.basename(n) for n in files)}
            save_cache_manifest(doc_id, manifest)
            print(f"  📐  WorPT: wrote {len(files)} files for plan {work_plan_id}")
        else:
            print(f"  📐  WorPT: digest unchanged — kept cached files")
        # Surface plan checks (shown on every compile, per design).
        for c in checks:
            lvl      = str(c.get("level", "")).lower()
            type_lbl = "Error" if lvl == "fix" else "Warning"
            item     = c.get("item", ""); msg = c.get("message", "")
            log_items.append(format_log_item("WorPT", "0", type_lbl, "WorPT",
                f"[{item}] {msg}" if item else msg))
        return log_items

    # Not OK: never compile with a different plan's leftovers (R2).
    if id_changed:
        _worpt_clear_cached_files(cache_dir, cached)
        manifest["worpt"] = {"id": work_plan_id, "digest": "", "files": []}
        save_cache_manifest(doc_id, manifest)

    if kind == 'error':
        code, message = rest
        log_items.append(format_log_item("WorPT", "0", "Error", "WorPT",
            f"WorPT could not provide the work-plan tables ({code}): {message}"))
        return log_items

    # kind == 'down'
    reason    = rest[0] if rest else "unreachable"
    worpt_sty = os.path.join(cache_dir, "worpt.sty")
    if (not id_changed) and cached.get("id") == work_plan_id and os.path.exists(worpt_sty):
        log_items.append(format_log_item("WorPT", "0", "Warning", "WorPT",
            "WorPT is unreachable; compiling with the last-fetched work-plan tables, "
            "which may be out of date."))
    else:
        log_items.append(format_log_item("WorPT", "0", "Error", "WorPT",
            f"WorPT is unreachable and no current cached tables are available for this work plan ({reason})."))
    return log_items


# ==========================================
# 📄  PDF ENCODER FOR RESPONSE
# Returns PDF as base64 string for GAS to
# decode and write to Drive via DriveApp.
# ==========================================

def encode_pdf_for_response(cache_dir, job_name):
    pdf_path = os.path.join(cache_dir, job_name + '.pdf')
    if not os.path.exists(pdf_path): return None
    with open(pdf_path, 'rb') as f:
        pdf_b64 = base64.b64encode(f.read()).decode('utf-8')
    print(f"  ✅  PDF encoded ({os.path.getsize(pdf_path):,} bytes)")
    return pdf_b64

# ==========================================
# 🗜️  ZIP DOWNLOAD TOKEN
# Zip is saved to cache dir. A one-time token
# is returned to GAS which fetches it via
# GET /download/<token>. Token expires in 10min.
# ==========================================

def create_download_token(zip_path, filename):
    """Creates a one-time download token for a zip file."""
    token = secrets.token_urlsafe(32)
    expires = time.time() + 600  # 10 minutes
    _download_tokens[token] = {
        'path': zip_path,
        'filename': filename,
        'expires': expires
    }
    return token

def cleanup_expired_tokens():
    """Removes expired download tokens."""
    now = time.time()
    expired = [t for t, v in _download_tokens.items() if v['expires'] < now]
    for t in expired:
        del _download_tokens[t]

# ==========================================
# 🚀 CHECK CACHE ENDPOINT
# GAS sends image manifest, VM returns list
# of filenames it needs (not cached or changed).
# ==========================================

@app.route("/check_cache", methods=["POST"])
@gootex_auth_required
def check_cache():
    try:
        data   = request.json
        doc_id = data.get("doc_id", "")
        images = data.get("images", [])  # [{filename, modified}, ...]

        if not doc_id:
            return jsonify({"status": "error", "needed": []}), 400
        refusal = lineage_refusal(data)
        if refusal:
            log_refusal('check_cache', data, refusal[0])
            return jsonify({"status": "error", "refused": True, "needed": [], "log": refusal[1]}), 200

        manifest = load_cache_manifest(doc_id)
        img_manifest = manifest.get("images", {})

        needed = []
        print(f"  🔍 img_manifest keys: {list(img_manifest.keys())}")
        for img in images:
            filename = flatten_image_path(img.get("filename", ""))
            modified = img.get("modified", "")
            if not filename: continue
            cached = img_manifest.get(filename, {})
            print(f"  🔍 checking: '{filename}' cached={bool(cached)} modified_match={cached.get('modified')==modified}")
            if cached.get("modified") != modified:
                needed.append(filename)
        print(f"  🔍 needed: {needed}")
        print(f"  🔍 Cache check: {len(images)} images, {len(needed)} needed for doc {doc_id[:8]}...")
        return jsonify({"status": "success", "needed": needed}), 200
    except:
        return jsonify({"status": "error", "needed": [], "log": traceback.format_exc()}), 500

# ==========================================
# 📥 DOWNLOAD ENDPOINT
# Serves zip files to GAS via one-time token.
# ==========================================

@app.route("/download/<token>", methods=["GET"])
@gootex_auth_required
def download_file(token):
    cleanup_expired_tokens()
    entry = _download_tokens.get(token)
    if not entry:
        return jsonify({"status": "error", "log": "Invalid or expired download token."}), 404
    if time.time() > entry['expires']:
        del _download_tokens[token]
        return jsonify({"status": "error", "log": "Download token expired."}), 410
    zip_path = entry['path']
    filename = entry['filename']
    if not os.path.exists(zip_path):
        return jsonify({"status": "error", "log": "File not found."}), 404
    # Invalidate token — one-time use
    del _download_tokens[token]
    return send_file(zip_path, as_attachment=True,
                     download_name=filename,
                     mimetype='application/zip')

# ==========================================
# 🚀 MAIN HANDLER
# ==========================================

@app.route("/", methods=["POST"])
@gootex_auth_required
def handle_request():
    # Lineage check first, outside the try/finally below, so a refused request never touches a compile lock.
    data_in = request.get_json(silent=True) or {}
    if data_in.get("task") != 'status':
        refusal = lineage_refusal(data_in)
        if refusal:
            log_refusal('request', data_in, refusal[0])
            return jsonify({"status": "error", "refused": True, "log": refusal[1]}), 200
    cache_dir      = None
    bibman_warn    = []
    bibman_library = None
    worpt_log      = []
    task           = None
    doc_id         = None
    try:
        data    = request.json
        task    = data.get("task")
        doc_id  = data.get("doc_id", "unknown")
        # Reject duplicate compile requests for same document
        if task == "compile":
            os.makedirs(get_cache_dir(doc_id), exist_ok=True)
            lock_path = _get_lock_path(doc_id)
            if os.path.exists(lock_path):
                try: lock_age = time.time() - os.path.getmtime(lock_path)
                except OSError: lock_age = 0
                if lock_age < COMPILE_STALE_LOCK_SECONDS:
                    print(f"  ⚠️  Duplicate compile rejected for {doc_id[:8]}... (lock {int(lock_age)}s old)")
                    return jsonify({"status": "busy", "log": "⏳ Compile already in progress — please wait."})
                # Lock is older than any real compile → the previous run was cut off
                # (worker killed) before it could finish or release. Any .aux it left
                # may be half-written, so clear the intermediates, then take a fresh lock.
                print(f"  ♻️  Stale compile lock ({int(lock_age)}s) for {doc_id[:8]}... — previous run was interrupted; clearing intermediates")
                _discard_aux_intermediates(get_cache_dir(doc_id))
                try: os.remove(lock_path)
                except OSError: pass
            open(lock_path, 'w').close()
        # ----------------------------------------------------------
        # CHANGE TRACKING — list snapshots / make a change-marked (diff) PDF
        # Isolated from compile: these never run the normal compile, so a normal compile
        # and its PDF are never slowed or put at risk. make_diff compares two saved
        # snapshots (or a snapshot vs the current text) using the images, .bib and style
        # files already cached from earlier compiles.
        # ----------------------------------------------------------
        if task == "history_list":
            return jsonify({"status": "success",
                            "snapshots": _list_snapshots(get_cache_dir(doc_id))}), 200

        if task == "make_diff":
            cache_dir = get_cache_dir(doc_id)
            job_name  = os.path.splitext(data.get("main_name") or "main.tex")[0]
            start_id  = data.get("start_id")
            stop_id   = data.get("stop_id") or ""   # empty => compare against the current version
            if not start_id:
                return jsonify({"status": "error", "diff_status": "failed",
                    "log": format_log_item("Change tracking", "0", "Error", "Change tracking",
                        "Pick a Start version from the history first.")}), 200
            base_txt = _read_snapshot(cache_dir, start_id)
            if base_txt is None:
                return jsonify({"status": "error", "diff_status": "failed",
                    "log": format_log_item("Change tracking", "0", "Error", "Change tracking",
                        "The Start version is no longer in history (it aged out). Pick another start point.")}), 200
            if stop_id:
                # Two fixed points: the earlier one is the baseline so additions/deletions read correctly.
                a, b = sorted([start_id, stop_id])
                base_txt = _read_snapshot(cache_dir, a)
                to_txt   = _read_snapshot(cache_dir, b)
                if base_txt is None or to_txt is None:
                    return jsonify({"status": "error", "diff_status": "failed",
                        "log": format_log_item("Change tracking", "0", "Error", "Change tracking",
                            "One of the chosen versions is no longer in history (it aged out). Pick another point.")}), 200
                start_tag, to_tag = a, b
            else:
                to_txt = flatten_tex_image_paths(data.get("main_text", "") or "")
                if extract_bibman_library(to_txt):
                    to_txt = strip_bibman_prefix(to_txt)
                start_tag = start_id
                to_tag    = "present-" + time.strftime("%Y%m%d-%H%M%S", time.localtime())
            base_tmp = os.path.join(cache_dir, "_gootex_base.tex")
            cur_tmp  = os.path.join(cache_dir, "_gootex_cur.tex")
            b64, dstatus = None, "failed"
            try:
                with open(base_tmp, "w", encoding="utf-8") as f: f.write(base_txt)
                with open(cur_tmp, "w", encoding="utf-8") as f: f.write(to_txt)
                b64, dstatus = _build_diff_pdf(cache_dir, job_name, base_tmp, cur_tmp, os.environ.copy())
            except Exception as e:
                print(f"  ⚠️  make_diff failed: {e}")
            finally:
                for t in (base_tmp, cur_tmp):
                    try: os.remove(t)
                    except OSError: pass
            resp = {"status": "success" if b64 else "error", "diff_status": dstatus}
            if b64:
                resp["diff_pdf_base64"]   = b64
                resp["diff_pdf_filename"] = f"{job_name}-diff-{start_tag}__{to_tag}.pdf"
                resp["log"] = "✅ Change-marked PDF saved to the Compiled folder."
            else:
                resp["log"] = "⚠️ Could not build the change-marked PDF — latexdiff may be missing, or the marked-up file didn't compile. Your other PDFs are unaffected."
            return jsonify(resp), 200
        # ----------------------------------------------------------
        # SHARED STYLE LIBRARY — list / fetch one / save one
        # Isolated from compile: these never run pdflatex and never touch a project's
        # cache or lock. A project still compiles against its own local copy of the style.
        # ----------------------------------------------------------
        if task == "shared_styles_list":
            return jsonify({"status": "success", "styles": _list_shared_styles()}), 200

        if task == "shared_style_get":
            content = _read_shared_style(data.get("style_name"))
            if content is None:
                return jsonify({"status": "error",
                                "message": "That shared style file was not found."}), 200
            return jsonify({"status": "success",
                            "style_name": _safe_style_name(data.get("style_name")),
                            "content": content}), 200

        if task == "shared_style_save":
            ok, msg, created = _save_shared_style(data.get("style_name"), data.get("content"))
            if not ok:
                return jsonify({"status": "error", "message": msg}), 200
            return jsonify({"status": "success",
                            "style_name": _safe_style_name(data.get("style_name")),
                            "created": created, "message": msg}), 200

        if task == "shared_style_delete":
            ok, msg = _delete_shared_style(data.get("style_name"))
            return jsonify({"status": "success" if ok else "error", "message": msg}), 200

        if task == "shared_style_rename":
            ok, msg, new_name = _rename_shared_style(data.get("style_name"), data.get("new_name"))
            if not ok:
                return jsonify({"status": "error", "message": msg}), 200
            return jsonify({"status": "success", "style_name": new_name, "message": msg}), 200
        # ----------------------------------------------------------
        # STATUS
        # ----------------------------------------------------------
        if task == 'status':
            return jsonify({'status': 'success', 'ai_active': ai_enabled})

        # ----------------------------------------------------------
        # ASK AI
        # ----------------------------------------------------------
        if task == 'ask_ai':
            if not ai_enabled:
                return jsonify({'status': 'error', 'answer': "⚠️ API Key missing."})
            error_msg       = data.get('error_msg', 'Unknown Error')
            context_snippet = (data.get('context') or "")[-1500:]
            system_gate     = ("ACT AS: Technical LaTeX Debugger. CONSTRAINTS: < 50 words. "
                               "Bulleted shorthand only. NO filler. "
                               "OUTPUT: 1. Cause. 2. Fix. 3. Warning.")
            try:
                response = ai_client.models.generate_content(
                    model=GEMINI_MODEL,
                    contents=f"{system_gate}\n\nERROR:\n{error_msg}\n\nCONTEXT:\n{context_snippet}"
                )
                return jsonify({'status': 'success', 'answer': response.text})
            except Exception as e:
                return jsonify({'status': 'error', 'answer': f"AI Error: {str(e)}"}), 200

        # ----------------------------------------------------------
        # WORPT BLOCKS (Part B) — sidebar proxy to WorPT: returns the plan's
        # table names, paste-in blocks (incl. blocks['worpt'] = the \usepackage
        # line), title and checks. The WorPT read-only key never leaves the VM.
        # ----------------------------------------------------------
        if task == 'worpt_blocks':
            work_plan_id = (data.get('worpt_id') or '').strip()
            if not re.match(r'^[A-Za-z0-9_-]{12}$', work_plan_id):
                return jsonify({'status': 'error', 'code': 'bad_id',
                                'message': 'Work plan ID is missing or malformed (expected 12 characters).'}), 200
            if not WORPT_SECRET:
                return jsonify({'status': 'error', 'code': 'unreachable',
                                'message': 'WorPT read-only key is not configured on the server.'}), 200
            wurl = f"{WORPT_URL}/api/proposals/{work_plan_id}/tables?files=1"
            try:
                wresp = http_requests.get(wurl, headers={"X-WorPT-Credential": WORPT_SECRET}, timeout=15)
                wdata = wresp.json()
            except http_requests.exceptions.RequestException as e:
                return jsonify({'status': 'error', 'code': 'unreachable',
                                'message': f'WorPT is unreachable: {e}'}), 200
            except Exception as e:
                return jsonify({'status': 'error', 'code': 'internal',
                                'message': f'WorPT sent an unreadable reply: {e}'}), 200
            if wdata.get('status') != 'ok':
                return jsonify({'status': 'error', 'code': wdata.get('code', 'unknown'),
                                'message': wdata.get('message', '')}), 200
            blocks = wdata.get('blocks', {}) or {}
            tables = [k for k in blocks.keys() if k != 'worpt']   # preserve WorPT's order; WorPT decides the ordering
            # descriptions, groups and settings are sidebar-only fields WorPT may send:
            # a short human blurb per table, a group label (e.g. Anonymized / Not
            # anonymized), and a per-table guide to the LaTeX settings that customize it.
            # Passed straight through; absent until WorPT adds them, which is harmless.
            return jsonify({'status': 'ok',
                            'title':  (wdata.get('work_plan', {}) or {}).get('title', ''),
                            'tables': tables,
                            'blocks': blocks,
                            'descriptions': wdata.get('descriptions', {}) or {},
                            'groups': wdata.get('groups', {}) or {},
                            'settings': wdata.get('settings', {}) or {},
                            'checks': wdata.get('checks', []) or []}), 200

        # ----------------------------------------------------------
        # WORPT PREVIEW — sidebar proxy to WorPT: returns a rendered picture of
        # ONE table (base64 PNG per page) so the WorPT tab can show a live
        # thumbnail on click. Nothing is written to disk here and nothing goes
        # into the compile folder; the read-only key never leaves the VM. The
        # server→WorPT wait is deliberately short (20s): WorPT draws one table
        # at a time and caches each picture on disk, so a cold draw that runs
        # past the wait is reported back as 'drawing' (the sidebar then asks the
        # user to click preview again, and the retry lands on the cached PNG)
        # rather than holding the single worker for a long queue of drawings.
        # ----------------------------------------------------------
        if task == 'worpt_preview':
            work_plan_id = (data.get('worpt_id') or '').strip()
            name         = (data.get('name') or '').strip()
            if not re.match(r'^[A-Za-z0-9_-]{12}$', work_plan_id):
                return jsonify({'status': 'error', 'code': 'bad_id',
                                'message': 'Work plan ID is missing or malformed (expected 12 characters).'}), 200
            if not re.match(r'^[A-Za-z0-9_-]{1,64}$', name):
                return jsonify({'status': 'error', 'code': 'bad_name',
                                'message': 'Table name is missing or malformed.'}), 200
            if not WORPT_SECRET:
                return jsonify({'status': 'error', 'code': 'unreachable',
                                'message': 'WorPT read-only key is not configured on the server.'}), 200
            wurl = f"{WORPT_URL}/api/proposals/{work_plan_id}/tables/{name}?preview=1"
            try:
                wresp = http_requests.get(wurl, headers={"X-WorPT-Credential": WORPT_SECRET}, timeout=20)
            except http_requests.exceptions.Timeout:
                print(f"  ⏳  WorPT preview still drawing (>20s): {name}")
                return jsonify({'status': 'drawing'}), 200
            except http_requests.exceptions.RequestException as e:
                return jsonify({'status': 'error', 'code': 'unreachable',
                                'message': f'WorPT is unreachable: {e}'}), 200
            try:
                wdata = wresp.json()
            except Exception as e:
                return jsonify({'status': 'error', 'code': 'internal',
                                'message': f'WorPT sent an unreadable reply: {e}'}), 200
            if not isinstance(wdata, dict):
                return jsonify({'status': 'error', 'code': 'internal',
                                'message': 'WorPT sent an unexpected reply.'}), 200
            # A top-level error (e.g. no such table) can come back with no preview.
            if wdata.get('error'):
                return jsonify({'status': 'error', 'code': 'worpt', 'message': wdata.get('error')}), 200
            # WorPT returns the whole table object; the drawn picture is nested under
            # its 'preview' key:  preview.pages = [base64 PNG, ...] (one per page),
            # preview.document_class, preview.seconds, or preview.error if the draw
            # failed. (The ?preview=1 flag stays in the query string, set on wurl above.)
            preview = wdata.get('preview') or {}
            if preview.get('error'):
                return jsonify({'status': 'error', 'code': 'worpt', 'message': preview.get('error')}), 200
            pages = preview.get('pages') or []
            if not pages:
                return jsonify({'status': 'error', 'code': 'empty',
                                'message': 'WorPT returned no picture for this table.'}), 200
            print(f"  🖼️  WorPT preview: {name} — {len(pages)} page(s)")
            return jsonify({'status': 'ok', 'pages': pages,
                            'document_class': preview.get('document_class', ''),
                            'seconds': preview.get('seconds')}), 200

        # ----------------------------------------------------------
        # SETUP CACHE DIR
        # ----------------------------------------------------------
        cache_dir  = get_cache_dir(doc_id)
        manifest   = load_cache_manifest(doc_id)

        raw_path   = data.get("full_path", "").strip()
        file_name  = os.path.basename(raw_path)
        if not file_name.endswith(".tex"): file_name += ".tex"
        job_name   = os.path.splitext(file_name)[0]

        # ----------------------------------------------------------
        # OPTIMIZE
        # ----------------------------------------------------------
        if task == "optimize":
            count, files = run_image_optimizer(cache_dir)
            return jsonify({"status": "success", "log": f"✅ Compressed {count} images.", "files": files})

        if task == "compress_image":
            filename  = data.get("filename", "")
            b64       = data.get("base64", "")
            mime_type = data.get("mime", "image/png")
            if not filename or not b64:
                return jsonify({"status": "error", "log": "Missing filename or image data."}), 400
            tmp_dir = None
            try:
                img_bytes   = base64.b64decode(b64)
                tmp_dir     = tempfile.mkdtemp(prefix="gootex_compress_", dir=PROCESSING_BASE)
                # The temporary copies get fixed names (only the extension is kept, which tells magick the format),
                # so whatever the image is called, nothing is written outside tmp_dir; the reply still uses its name.
                ext = os.path.splitext(filename)[1].lower()
                if not re.fullmatch(r"\.[a-z0-9]{1,5}", ext):
                    ext = {"image/jpeg": ".jpg", "image/tiff": ".tif", "image/gif": ".gif"}.get(mime_type, ".png")
                src_path    = os.path.join(tmp_dir, "original" + ext)
                dst_path    = os.path.join(tmp_dir, "compressed" + ext)
                with open(src_path, "wb") as f:
                    f.write(img_bytes)
                magick_compress(src_path, dst_path)
                if not os.path.exists(dst_path):
                    return jsonify({"status": "error", "log": "Compression failed — magick produced no output."}), 500
                with open(dst_path, "rb") as f:
                    compressed_b64 = base64.b64encode(f.read()).decode("utf-8")
                original_size   = len(img_bytes)
                compressed_size = os.path.getsize(dst_path)
                print(f"  🗜️  Manual compress: {filename} ({original_size:,} → {compressed_size:,} bytes)")
                return jsonify({
                    "status":           "success",
                    "compressed_base64": compressed_b64,
                    "original_size":    original_size,
                    "compressed_size":  compressed_size,
                    "log":              f"✅ {filename}: {original_size//1024:,}KB → {compressed_size//1024:,}KB"
                })
            except Exception as e:
                return jsonify({"status": "error", "log": f"Compression error: {e}"}), 500
            finally:
                if tmp_dir: shutil.rmtree(tmp_dir, ignore_errors=True)

        # ----------------------------------------------------------
        # WRITE TEXT FILES TO CACHE (always fresh)
        # ----------------------------------------------------------
        raw_text = data.get("main_text", "") or data.get("raw_text", "")
        raw_text = strip_gootex_banner(raw_text)   # drop the on-screen launch banner
        if task == "compile":
            raw_text = inject_metadata(raw_text, data.get("user"), file_name)

        # Flatten image paths in tex source before writing
        # Also strip bibman: prefix so pdflatex sees normal \bibliography{}
        flattened_text = flatten_tex_image_paths(raw_text)
        bibman_library = extract_bibman_library(flattened_text)
        if bibman_library:
            flattened_text = strip_bibman_prefix(flattened_text)
            if task == "compile":
                # Write empty .bib placeholder so pdflatex doesn't crash on first pass
                empty_bib_path = os.path.join(cache_dir, bibman_library + ".bib")
                if not os.path.exists(empty_bib_path):
                    with open(empty_bib_path, "w") as f:
                        f.write("% GooTeX BibMan placeholder — will be populated after first pass\n")
                    print(f"  📄  Created empty placeholder: {bibman_library}.bib")
                # Check for stale .aux — if it doesn't reference the correct
                # bibman library, delete it so pdflatex regenerates it fresh.
                # This happens once when upgrading from pre-bibman: stripping.
                aux_path = os.path.join(cache_dir, job_name + '.aux')
                if os.path.exists(aux_path):
                    with open(aux_path, 'r', errors='ignore') as f:
                        aux_content = f.read()
                    if f'\\bibdata{{{bibman_library}}}' not in aux_content:
                        print(f"  🔍 Stale .aux detected (missing \\bibdata{{{bibman_library}}}) — removing for fresh generation")
                        os.remove(aux_path)
                        bbl_path = os.path.join(cache_dir, job_name + '.bbl')
                        if os.path.exists(bbl_path):
                            os.remove(bbl_path)
                            print(f"  🔍 Removed stale .bbl")

        with open(os.path.join(cache_dir, file_name), "w", encoding="utf-8") as f:
            f.write(flattened_text)

        # Write sub_docs — text files and images
        sub_docs       = data.get("sub_docs", [])
        bib_in_payload = False
        img_manifest   = manifest.get("images", {})
        compression_notes = []

        if isinstance(sub_docs, list):
            for doc_obj in sub_docs:
                d_name    = doc_obj.get("name")
                d_content = doc_obj.get("content")
                if not d_name or d_content is None: continue

                if d_name.startswith("__image__"):
                    # Binary image — decode base64 and write to cache (flat)
                    actual_filename = flatten_image_path(d_name[len("__image__"):])
                    if isinstance(d_content, dict) and "base64" in d_content:
                        try:
                            img_bytes = base64.b64decode(d_content["base64"])
                            img_path  = os.path.join(cache_dir, actual_filename)
                            with open(img_path, "wb") as f:
                                f.write(img_bytes)
                            # Update image manifest with new modified timestamp
                            img_manifest[actual_filename] = {
                                "modified": d_content.get("modified", "")
                            }
                            # Auto-compress if over 1.5MB and not flagged _NOCOMPRESS
                            img_size = len(img_bytes)
                            if img_size > 1.5 * 1024 * 1024 and "_NOCOMPRESS" not in actual_filename:
                                name, ext = os.path.splitext(actual_filename)
                                backup_path = os.path.join(cache_dir, f"{name}_UNCOMPRESSED{ext}")
                                if not os.path.exists(backup_path):
                                    os.rename(img_path, backup_path)
                                    magick_compress(backup_path, img_path)
                                    compressed_size = os.path.getsize(img_path) if os.path.exists(img_path) else 0
                                    print(f"  🗜️  Auto-compressed: {actual_filename} ({img_size:,} → {compressed_size:,} bytes)")
                                    compression_notes.append(f"Info:0:Info:GooTeX:🗜️ Auto-compressed: {actual_filename} ({img_size//1024:,}KB → {compressed_size//1024:,}KB)")


                                else:
                                    print(f"  🖼️  Cached image: {actual_filename} ({img_size:,} bytes, already compressed)")
                            else:
                                print(f"  🖼️  Cached image: {actual_filename} ({img_size:,} bytes)")
                        except Exception as e:
                            print(f"  ⚠️  Image decode failed for {actual_filename}: {e}")
                    else:
                        print(f"  ⚠️  Image skipped (unexpected format) for {actual_filename}: type={type(d_content)}")
                else:
                    # Text file — flatten any image paths within it too
                    flat_name = os.path.basename(d_name)
                    content   = flatten_tex_image_paths(d_content) if flat_name.endswith('.tex') else d_content
                    with open(os.path.join(cache_dir, flat_name), "w", encoding="utf-8") as f:
                        f.write(content)
                    if flat_name.lower().endswith(".bib"):
                        bib_in_payload = True

        # Save updated image manifest
        manifest["images"] = img_manifest
        save_cache_manifest(doc_id, manifest)
        print(f"  🔍 compression_notes: {compression_notes}")
        if compression_notes:
            compiler_log_prefix = "\n".join(compression_notes) + "\n"
        else:
            compiler_log_prefix = "" 

        # ----------------------------------------------------------
        # WORPT INTEGRATION
        # If the Doc names a WorPT work plan (% worpt: <ID>), fetch its ten
        # table files into cache_dir now — BEFORE pdflatex — so \usepackage{worpt}
        # and \input{<table>} resolve. Runs for compile/draft/wordcount/zip (any
        # task that reaches here). Log lines appended after the compile below.
        # ----------------------------------------------------------
        worpt_id, worpt_bad = extract_worpt_id(flattened_text)
        if worpt_id or worpt_bad:
            worpt_log = apply_worpt_tables(cache_dir, doc_id, worpt_id, manifest,
                                           marker_malformed=worpt_bad)

        # ----------------------------------------------------------
        # COMPILE ENVIRONMENT
        # TEXINPUTS includes cache_dir so pdflatex finds all files
        # ----------------------------------------------------------
        env = os.environ.copy()
        env['TEXINPUTS'] = f".:{cache_dir}:"
        env['BIBINPUTS'] = f".:{cache_dir}:"
        print(f"🚀 Building: {job_name}  [task={task}]  doc={doc_id[:8]}...")

        def run_wc_task():
            wc = "0"
            try:
                with open(os.path.join(cache_dir, file_name), 'r') as f:
                    flat = flatten_latex_project(cache_dir, f.read())
                wc_file = os.path.join(cache_dir, "wc.tex")
                with open(wc_file, 'w') as f: f.write(flat)
                out   = subprocess.getoutput(f"texcount -sum -1 \"{wc_file}\" 2>/dev/null").strip()
                match = re.search(r'^(\d+)', out)
                if match: wc = match.group(1)
            except: pass
            return wc

        lint_log, wc = "", "0"
        aux_killed = False   # set if any pdflatex pass is terminated by a signal (OOM / time)
        with concurrent.futures.ThreadPoolExecutor() as executor:
            future_lint = executor.submit(run_linter, flattened_text)
            future_wc   = executor.submit(run_wc_task)

            # Restore cached aux files before first pdflatex pass
            AUX_EXTS = ['.aux', '.bbl', '.toc', '.lof', '.lot']
            for ext in AUX_EXTS:
                cached = os.path.join(cache_dir, job_name + ext)
                # aux files live in cache_dir which IS the working dir
                # so no copy needed — pdflatex finds them directly

            cmd = ["pdflatex", "-synctex=0", "-recorder", "-file-line-error",
                   "-halt-on-error", "-interaction=nonstopmode", f"-jobname={job_name}"]
            if task in ["draft", "wordcount", "zip"]: cmd.append("-draftmode")
            cmd.append(file_name)

            # Clean rebuild: when the sidebar's 🧹 button sets clean_aux, wipe this
            # document's LaTeX intermediates before the first pass so the ToC,
            # cross-references and bibliography rebuild from scratch. Cached images,
            # the BibMan .bib and WorPT tables are left in place (re-validated anyway).
            if task == "compile" and data.get("clean_aux"):
                _cleaned = []
                for _ext in (".aux", ".toc", ".out", ".bbl", ".blg", ".fls",
                             ".log", ".lof", ".lot", ".brf", ".bcf", ".run.xml",
                             ".synctex.gz"):
                    _p = os.path.join(cache_dir, job_name + _ext)
                    if os.path.exists(_p):
                        try: os.remove(_p); _cleaned.append(os.path.basename(_p))
                        except Exception: pass
                print(f"  🧹 clean_aux: removed {len(_cleaned)} cached auxiliary file(s) before compile")

            sub = subprocess.run(cmd, cwd=cache_dir, capture_output=True, text=True, errors="replace", env=env)
            if sub.returncode < 0: aux_killed = True   # negative = killed by signal, not a LaTeX error

            # ----------------------------------------------------------
            # BIBTEX / BIBMAN PASS (compile only)
            #
            # Three cases:
            # A. \bibliography{bibman:LibraryName.bib} in source:
            #    tex was already stripped of prefix before writing.
            #    Write empty .bib placeholder, run first pdflatex pass
            #    to get .aux, then fetch real entries from BibMan.
            # B. .bib arrived in payload (user-supplied):
            #    Use it as-is — BibMan never called.
            # C. No .bib at all:
            #    Try BibMan with no library name specified.
            # ----------------------------------------------------------
            if task == "compile" and os.path.exists(os.path.join(cache_dir, job_name + ".aux")):

                bibman_library = extract_bibman_library(raw_text)
                print(f"  🔍 compile handler: bibman_library={bibman_library}, bib_in_payload={bib_in_payload}")

                if bibman_library:
                    # Case A — bibman: prefix detected
                    print(f"  🔍 Case A: bibman: prefix detected, library={bibman_library}")
                    bibman_warn = apply_bibman_bib(
                        cache_dir, file_name, job_name, bibman_library)
                    # A5 — if a local .bib was ALSO uploaded, merge it as a FALLBACK:
                    # BibMan wins on duplicate keys, the local .bib fills only the gaps.
                    if bib_in_payload:
                        lib_bib  = bibman_library + ".bib"
                        lib_path = os.path.join(cache_dir, lib_bib)
                        cited    = get_used_citations_from_aux(cache_dir, file_name)
                        try:
                            with open(lib_path, encoding="utf-8") as f: cur = f.read()
                        except Exception: cur = ""
                        merged, bibman_warn, a5_notes = merge_local_bib(
                            cache_dir, lib_bib, cur, cited, bibman_warn)
                        if merged != cur:
                            with open(lib_path, "w", encoding="utf-8") as f: f.write(merged)
                            print(f"  📚  A5: merged local .bib fallback into {lib_bib}")
                        for nt in a5_notes: print(f"  ℹ️  A5 local .bib: {nt}")
                elif not bib_in_payload:
                    # Case C — no .bib at all
                    print(f"  🔍 Case C: no .bib in payload, trying BibMan without library name")
                    bibman_warn = apply_bibman_bib(
                        cache_dir, file_name, job_name, None)
                else:
                    print(f"  🔍 Case B: .bib arrived in payload — using as-is, BibMan skipped")

                # Log bibtex run
                print(f"  🔍 Running bibtex on {job_name}...")
                bibtex_result = subprocess.run(["bibtex", job_name],
                               cwd=cache_dir, capture_output=True, text=True, errors="replace", env=env)
                print(f"  🔍 bibtex returncode: {bibtex_result.returncode}")
                if bibtex_result.stdout: print(f"  🔍 bibtex stdout: {bibtex_result.stdout[:300]}")
                if bibtex_result.stderr: print(f"  🔍 bibtex stderr: {bibtex_result.stderr[:200]}")

                _mid = subprocess.run(cmd, cwd=cache_dir, capture_output=True, env=env)
                if _mid.returncode < 0: aux_killed = True
                sub = subprocess.run(cmd, cwd=cache_dir,
                                     capture_output=True, text=True, errors="replace", env=env)
                if sub.returncode < 0: aux_killed = True
                print(f"  🔍 final pdflatex returncode: {sub.returncode}")

            lint_log, wc = future_lint.result(), future_wc.result()

        # Parse the final pass's stdout AND the .log file. The .log file is the
        # source of truth — on some failures stdout comes back empty while the .log
        # still holds the error, which otherwise left the Logs tab silent. Both are
        # fed to parse_latex_log together; its own seen-set drops duplicates.
        _log_src = sub.stdout or ""
        _logfile = os.path.join(cache_dir, job_name + ".log")
        if os.path.exists(_logfile):
            try:
                with open(_logfile, "r", encoding="utf-8", errors="replace") as _lf:
                    _log_src = _log_src + "\n" + _lf.read()
            except Exception:
                pass
        compiler_log = parse_latex_log(_log_src)

        # A pdflatex pass was terminated by a signal (ran out of memory or time), so the
        # .aux it was writing is likely truncated. Clear this doc's intermediates now so
        # the NEXT compile can't reuse a half-written .aux (which otherwise dies at
        # \begin{document}). The compile just needs to be run again.
        if task == "compile" and aux_killed:
            _n = _discard_aux_intermediates(cache_dir)
            print(f"  ♻️  pdflatex terminated by signal — cleared {_n} intermediate file(s); next compile rebuilds cleanly")
            _cut = format_log_item(job_name + ".tex", "0", "Error", "Compiler",
                                   "The compile was cut off before it finished (it likely ran out of memory or time). "
                                   "Its intermediate files were cleared — please compile again.")
            compiler_log = (_cut + ("\n" + compiler_log if compiler_log else "")).strip()

        # Never fail silently: if a compile returned an error and produced no PDF,
        # put an explicit failure line at the top of the log so the sidebar always
        # shows a reason, even if parsing found nothing quotable.
        elif task == "compile" and sub.returncode != 0 and \
           not os.path.exists(os.path.join(cache_dir, job_name + ".pdf")):
            _fail = format_log_item(job_name + ".tex", "0", "Error", "Compiler",
                                    "Compile failed — no PDF produced. Fix the error(s) below and recompile.")
            compiler_log = (_fail + ("\n" + compiler_log if compiler_log else "")).strip()

        # Append BibMan warnings if any keys were missing
        if bibman_warn:
            warn_lines = "\n".join(
                format_log_item("BibMan", "0", "Warning", "BibMan",
                                f"Key not found in BibMan library: {k}")
                for k in bibman_warn
            )
            compiler_log = (compiler_log + "\n" + warn_lines).strip()

        # Append WorPT checks / errors / offline warnings to the log
        if worpt_log:
            compiler_log = (compiler_log + "\n" + "\n".join(worpt_log)).strip()

        # Update last_compiled in manifest
        manifest["last_compiled"] = datetime.datetime.utcnow().isoformat()
        save_cache_manifest(doc_id, manifest)

        # ----------------------------------------------------------
        # ZIP TASK — build submission package
        # ----------------------------------------------------------
        if task == "zip":
            try:
                staging_dir = os.path.join(cache_dir, "submission_staging")
                if os.path.exists(staging_dir): shutil.rmtree(staging_dir)
                os.makedirs(staging_dir)
                # Use .fls to find exactly what pdflatex read
                fls_path = os.path.join(cache_dir, f"{job_name}.fls")
                included = set()
                if os.path.exists(fls_path):
                    with open(fls_path, 'r') as f:
                        for line in f:
                            if line.startswith("INPUT "):
                                path = line.split("INPUT ")[1].strip()
                                # Resolve relative paths against cache_dir
                                if not os.path.isabs(path):
                                    path = os.path.join(cache_dir, path)
                                if os.path.exists(path):
                                    # Only include files from cache_dir — excludes all system LaTeX files
                                    if not path.startswith(cache_dir):
                                        continue
                                    fname = os.path.basename(path)
                                    # Exclude intermediate files
                                    if not any(path.endswith(e) for e in
                                               ['.aux', '.bbl', '.toc', '.lof', '.lot',
                                                '.log', '.fls', '.out', '.synctex.gz',
                                                'cache_manifest.json']):
                                        included.add(path)

                # Always include .bib files from cache_dir (not in .fls since bibtex reads them)
                for fname in os.listdir(cache_dir):
                    if fname.endswith('.bib') and '_bibman' not in fname:
                        included.add(os.path.join(cache_dir, fname))

                # Copy included files to staging (already flat)
                for path in included:
                    fname = os.path.basename(path)
                    if fname.startswith('_'): continue
                    shutil.copy2(path, os.path.join(staging_dir, fname))

                # Always include the compiled PDF
                pdf_path = os.path.join(cache_dir, job_name + '.pdf')
                if os.path.exists(pdf_path):
                    shutil.copy2(pdf_path, os.path.join(staging_dir, job_name + '.pdf'))

                # Create zip
                zip_name = f"{job_name}_SUBMISSION.zip"
                zip_path = os.path.join(cache_dir, zip_name)
                shutil.make_archive(
                    os.path.join(cache_dir, job_name + "_SUBMISSION"),
                    'zip', staging_dir)

                # Clean up staging dir
                shutil.rmtree(staging_dir)

                # Create download token
                token = create_download_token(zip_path, zip_name)
                return jsonify({
                    "status":        "success",
                    "log":           "✅ Submission package created.",
                    "zip_filename":  zip_name,
                    "download_token": token
                }), 200

            except Exception as e:
                return jsonify({"status": "error", "log": str(e)}), 200

        # ----------------------------------------------------------
        # COMPILE — encode PDF, .log, .bib, and .tex for response
        # All sent back to GAS for writing to Drive.
        # ----------------------------------------------------------
        pdf_b64   = None
        log_b64   = None
        bib_b64   = None
        tex_files = []
        if task == "compile":
            pdf_b64 = encode_pdf_for_response(cache_dir, job_name)
            # Encode .log file
            log_path = os.path.join(cache_dir, job_name + ".log")
            if os.path.exists(log_path):
                with open(log_path, 'rb') as f:
                    log_b64 = base64.b64encode(f.read()).decode('utf-8')
                print(f"  📋  Log encoded ({os.path.getsize(log_path):,} bytes)")
            # Encode .bib file (whichever one was used)
            bib_candidates = [
                os.path.join(cache_dir, job_name + ".bib"),
                os.path.join(cache_dir, job_name + "_bibman.bib"),
            ]
            if bibman_library:
                bib_candidates.insert(0, os.path.join(cache_dir, bibman_library + ".bib"))
            for bib_path in bib_candidates:
                if os.path.exists(bib_path) and os.path.getsize(bib_path) > 100:
                    with open(bib_path, 'rb') as f:
                        bib_b64 = base64.b64encode(f.read()).decode('utf-8')
                    print(f"  📚  Bib encoded: {os.path.basename(bib_path)} ({os.path.getsize(bib_path):,} bytes)")
                    break
            # Encode only the .tex files THIS document actually used. We read the
            # .fls (what pdflatex read this compile, -recorder is always on) the same
            # way the zip task does, so leftover, renamed, or draft .tex files sitting
            # in the cache are not shipped to Drive. The main .tex is always included;
            # wc*.tex (internal word-count temp) is always skipped.
            used_tex = set()
            fls_path = os.path.join(cache_dir, job_name + ".fls")
            if os.path.exists(fls_path):
                with open(fls_path, 'r', errors='ignore') as f:
                    for line in f:
                        if not line.startswith("INPUT "): continue
                        p = line.split("INPUT ", 1)[1].strip()
                        if not os.path.isabs(p): p = os.path.join(cache_dir, p)
                        p = os.path.normpath(p)
                        if p.startswith(cache_dir) and p.endswith(".tex") and os.path.exists(p):
                            used_tex.add(os.path.basename(p))
            main_tex = job_name + ".tex"
            if os.path.exists(os.path.join(cache_dir, main_tex)): used_tex.add(main_tex)
            for fname in sorted(used_tex):
                if fname.startswith('wc'): continue
                tex_path = os.path.join(cache_dir, fname)
                try:
                    with open(tex_path, 'r', encoding='utf-8', errors='ignore') as f:
                        tex_files.append({
                            "filename": fname,
                            "content":  f.read()
                        })
                    print(f"  📄  Tex queued for Drive: {fname}")
                except Exception as e:
                    print(f"  ⚠️  Tex read failed for {fname}: {e}")

        # Save a change-tracking snapshot of every SUCCESSFUL compile, so the author can
        # later pick any past compiled version to diff against. Only successful compiles
        # are saved, so every point they can pick is known to compile. Best-effort and
        # isolated — it never affects the normal compile or its PDF.
        if task == "compile" and sub.returncode == 0:
            try:
                with open(os.path.join(cache_dir, job_name + ".tex"), "r", encoding="utf-8", errors="ignore") as _sf:
                    _save_snapshot(cache_dir, _sf.read())
            except OSError:
                pass

        response_data = {
            "status":     "success" if sub.returncode == 0 else "error",
            "log":        (compiler_log_prefix + compiler_log + "\n" + lint_log).strip(),
            "word_count": wc,
            "page_count": get_page_count_live(cache_dir, job_name)
        }
        if pdf_b64:
            response_data["pdf_base64"]   = pdf_b64
            response_data["pdf_filename"] = job_name + ".pdf"
        if log_b64:
            response_data["log_base64"]   = log_b64
            response_data["log_filename"] = job_name + ".log"
        if bib_b64:
            response_data["bib_base64"]   = bib_b64
            response_data["bib_filename"] = (bibman_library or job_name) + ".bib"
        if tex_files:
            response_data["tex_files"] = tex_files
        return jsonify(response_data), 200
    except:
        return jsonify({"status": "error", "log": traceback.format_exc()}), 500
    finally:
        if task == "compile" and doc_id:
            lock_path = _get_lock_path(doc_id)
            if os.path.exists(lock_path):
                os.remove(lock_path)
# ===========================================
@app.route("/health", methods=["GET", "POST"])
@gootex_auth_required
def health():
    return jsonify({"status": "healthy"}), 200

# ==========================================
# 🏁 SERVER ENTRY POINT
# ==========================================
def run_goo_server():
    port = int(os.environ.get('GOOTEX_PORT', 8082))
    print(f"🐸 GooTeX VM Server starting on port {port}")
    print(f"   AI enabled:    {ai_enabled}")
    print(f"   Cache base:    {CACHE_BASE}")
    print(f"   Processing:    {PROCESSING_BASE}")
    print(f"   Shared styles: {SHARED_STYLES_BASE}")
    print(f"   Auth enabled:  {bool(GOOTEX_SECRET)}")
    os.makedirs(CACHE_BASE, exist_ok=True)
    os.makedirs(PROCESSING_BASE, exist_ok=True)
    os.makedirs(SHARED_STYLES_BASE, exist_ok=True)
    app.run(host='127.0.0.1', port=port)

if __name__ == "__main__":
    run_goo_server()
