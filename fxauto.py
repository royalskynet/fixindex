#!/usr/bin/env python3
"""
fxauto.py — shadow-mode fixindex entry generator with de-individuation.
Usage: echo '...' | fxauto.py --shadow       (preview + dedup check)
       echo '...' | fxauto.py --commit       (write/supersede + re-index)
Input: lines in KEY: value format (SYMPTOM, ROOT, FIX, VERIFY)

去個案化 (借鏡 claude-mem-lite auto-dedup / supersede):
  - 建檔前先比對既有條目標題, 新經驗關鍵詞 (tgt ⊆ ts) 判定為重複經驗
  - 重複時取代舊條目 (保留線索, 少走彎路)
"""

import sys, os, json, re, subprocess, glob as _glob, tempfile, datetime
import time, unicodedata, socket, difflib
try:
    import fcntl
except ImportError:  # Windows: no flock -> msvcrt byte-range lock, same non-blocking semantics
    fcntl = None
    import msvcrt
from contextlib import contextmanager
import fxmeta
import fxsync

# B2: STRICT_DIR=1 且未顯式設定 → 禁止回退（module 載入即擋，不給任何執行路徑）
if fxsync.strict_dir_guard(os.environ.get('FIXINDEX_DIR')):
    sys.stderr.write("fixindex: STRICT_DIR: FIXINDEX_DIR 未顯式設定，拒絕回退\n")
    sys.exit(1)

FIXINDEX_DIR = os.environ.get('FIXINDEX_DIR',
    os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixes'))

# 去個案化：同主題（新舊 tgt⊆ts 或 overlap >= 門檻）即視為重複經驗
OVERLAP_THRESHOLD = 0.6
# Dedup guards (2026-09-21, fix 9299). The ratio below is over the OLD title's
# token count, so a stub title is trivially "covered" by any longer new one; and
# the CJK tokenizer emits bigrams, so one shared 3-char word already yields two
# matching tokens. Without these floors, `沙箱內 python3…` (3 tokens) got
# superseded by an unrelated entry sharing only the word 沙箱 (ratio 2/3).
MIN_OLD_TITLE_TOKENS = 6   # too short to judge -- never auto-supersede it
MIN_ABS_OVERLAP = 3        # >= ~2 real words, not one word counted twice as bigrams
# 2026-09-26: the tgt ⊆ ts path also needs a floor on the NEW title. A title cut
# at the first full-width paren (「OpenClaw 2026.9.6（Windows…」→ 3 tokens) is a
# subset of any entry naming the same product+version, so 9574 (gateway auth)
# superseded 9572 (portable node) — same product, different defect.
MIN_NEW_TITLE_TOKENS = 5


def _dup_fires(ts, tgt):
    """Pure dedup decision over old (ts) / new (tgt) title token sets."""
    if not ts or len(ts) < MIN_OLD_TITLE_TOKENS:
        return False
    inter = len(tgt & ts)
    if inter < MIN_ABS_OVERLAP:
        return False
    if tgt <= ts and len(tgt) >= MIN_NEW_TITLE_TOKENS:
        return True
    return inter / len(ts) >= OVERLAP_THRESHOLD


def _q(s):
    """統一 YAML quoting：一律經 fxmeta 的 quote/needs_quote，不手拼引號。

    防 YAML 特殊字元（`: `、`#`、`,`、引號、反斜線）破壞 frontmatter 純量欄位與
    block list item（0454/0458 教訓：三套寫檔實作格式互打、無跳脫 → 壞檔）。"""
    s = str(s)
    return fxmeta._yaml_quote(s) if fxmeta._needs_yaml_quotes(s) else s


def _intake_gate(rule):
    """INTAKE：建新條目前強制回答『未來的我知道了會不會表現不同』。
    只擋建新檔；append/supersede 不擋（個案本來就該當證據掛在既有條目下）。
    逃生門：FIXINDEX_NO_GATE=1。"""
    if os.environ.get('FIXINDEX_NO_GATE') == '1':
        return
    if rule and rule.strip():
        return
    print(
        "fixindex: INTAKE gate — 建新條目需要 RULE:（可泛化規則）\n"
        "  1. 拿掉本案的專案名／路徑／具體值，這條經驗還成立嗎？\n"
        "  2. 能不能提成「遇到這類問題先查什麼」的規則？\n"
        "  3. 真的只在個案有意義 → 不要建新條目，append 到既有條目當證據。\n"
        "\n"
        "  範例：\n"
        "    SYMPTOM: ...\n"
        "    ROOT: ...\n"
        "    FIX: ...\n"
        "    RULE: 佔位 key 填進 .env 比不填更糟——先清空佔位再排查 401\n"
        "\n"
        "  逃生門：FIXINDEX_NO_GATE=1",
        file=sys.stderr)
    sys.exit(1)


def _scan_next_id():
    """純掃描：取現有最大 ID + 1（不鎖，呼叫端須已持有 id_lock）。"""
    # 同 adr-tools：數值取 max（不能用字典序，'9999' > '10000'），%04d 只是最小寬度。
    used = [int(m.group(1)) for f in _glob.glob(os.path.join(FIXINDEX_DIR, '[0-9]*.md'))
            if (m := re.match(r'(\d+)-', os.path.basename(f)))]
    return f'{max(used, default=0) + 1:04d}'


ID_LOCK_TIMEOUT = float(os.environ.get('FIXINDEX_ID_LOCK_TIMEOUT', '5'))


class IdLockTimeout(Exception):
    """配號鎖等待逾時——另一寫行程持鎖過久，拒絕無鎖配號（fail loud）。"""


@contextmanager
def id_lock(timeout=ID_LOCK_TIMEOUT):
    """配號＋寫入的檔案鎖（fcntl.flock on $FIXINDEX_DIR/.id.lock，走既有 FIXINDEX_DIR 不寫死路徑）。

    - timeout（預設 5s）到 → 拋 IdLockTimeout（fail loud，不退回無鎖配號）
    - 鎖在例外路徑也會釋放（finally；fcntl.flock 與檔案描述子都關）
    """
    lock_path = os.path.join(FIXINDEX_DIR, '.id.lock')
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR, 0o644)
    deadline = time.monotonic() + timeout
    try:
        while True:
            try:
                if fcntl:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                else:
                    os.lseek(fd, 0, os.SEEK_SET)
                    msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
                break
            except OSError:
                if time.monotonic() >= deadline:
                    raise IdLockTimeout(
                        f'配號鎖等待逾時 {timeout:.0f}s（{lock_path}）：'
                        '另一寫行程持鎖過久，拒絕在無鎖下配號')
                time.sleep(0.05)
        try:
            yield
        finally:
            if fcntl:
                fcntl.flock(fd, fcntl.LOCK_UN)
            else:
                os.lseek(fd, 0, os.SEEK_SET)
                msvcrt.locking(fd, msvcrt.LK_UNLCK, 1)
    finally:
        os.close(fd)


def next_id(_locked=True):
    """掃描取 max+1。

    _locked=True（預設）：獨自呼叫時自行持鎖，適合 shadow/preview 等不寫入路徑。
    寫入路徑必須用 `with id_lock(): fid = next_id(_locked=False)` 把
    「配號→建檔」包在同一把鎖內，否則兩行程會在計算與寫入之間看到同一
    個 max，配出重複 ID（0616 競態）。
    """
    if _locked:
        with id_lock():
            return _scan_next_id()
    return _scan_next_id()


def _rewrite_id(path, old_id, new_id):
    """把單一條目檔的 id 改掉：frontmatter `id:`、body H1 的 `# NNNN `。回傳新路徑。"""
    txt = open(path, encoding='utf-8').read()
    txt = re.sub(r'(?m)^id:\s*"?%s"?\s*$' % re.escape(old_id), f'id: "{new_id}"', txt, count=1)
    txt = re.sub(r'(?m)^# %s ' % re.escape(old_id), f'# {new_id} ', txt, count=1)
    base = os.path.basename(path)
    new_path = os.path.join(os.path.dirname(path), new_id + base[len(old_id):])
    with open(new_path, 'w', encoding='utf-8', newline='\n') as f:
        f.write(txt)
    if new_path != path:
        os.remove(path)
    return new_path


def _repoint_refs(old_id, new_id, files):
    """本次寫入一起改到的其他檔，其 related/supersedes 指向舊 id → 改指新 id。

    只掃 `files`（這次寫入碰到的），不掃全庫：庫裡既有的 `"NNNN"` 引用指的是先
    佔到那個號的他機條目，跟著改會把舊連結接到錯的地方。只換引號包住的整個 id，
    不做裸字串取代（正文裡的 9473 可能是埠號、行號、別的 repo 的 issue）。
    """
    touched = []
    for f in files:
        if not os.path.exists(f) or not f.endswith('.md'):
            continue
        txt = open(f, encoding='utf-8').read()
        if not (txt.startswith('---\n') and txt.count('---\n') >= 2):
            continue
        head = txt.split('---\n')[1]
        if f'"{old_id}"' not in head:
            continue
        with open(f, 'w', encoding='utf-8', newline='\n') as fh:
            fh.write(txt.replace(head, head.replace(f'"{old_id}"', f'"{new_id}"'), 1))
        touched.append(f)
    return touched


def resolve_id_collision(paths, renames=None):
    """多裝置撞號的收尾：本機新建的條目若跟他機同號，改成新號。回傳新的 paths。

    配號鎖（flock on .id.lock）只鎖得住本機，兩台各自 pull-first 之後會在同一個
    max 上配號；先 push 的那台贏，後到的 rebase 完就得到兩個 `NNNN-*.md`。git 不
    會報衝突——檔名不同，兩份都留下——所以撞號一定要自己掃。

    只動 paths 裡的檔（那是本機這次寫的），他機那份不碰：先 push 的先得號。
    renames（選填 dict）收 {舊路徑: 新路徑}，呼叫端用來更正回報的 created。
    回傳的 paths 保留改名前的舊路徑：git add 要收到它才會 stage 那筆刪除，
    否則 commit 只加了新檔，遠端會同時留著新舊兩份。
    """
    out, renamed = [], []
    for p in paths:
        base = os.path.basename(p)
        m = re.match(r'^(\d+)-', base)
        if not m or not os.path.exists(p):
            out.append(p)
            continue
        old_id = m.group(1)
        me = os.path.realpath(p)
        siblings = [f for f in _glob.glob(os.path.join(FIXINDEX_DIR, f'{old_id}-*.md'))
                    if os.path.realpath(f) != me]
        if not siblings:
            out.append(p)
            continue
        with id_lock():
            new_id = _scan_next_id()
            new_path = _rewrite_id(p, old_id, new_id)
        out.extend([new_path, p])   # p 已不存在 → git add 收它 = stage 這筆刪除
        renamed.append((p, new_path))
        if renames is not None:
            renames[p] = new_path
        others = [q for q in paths if os.path.abspath(q) != os.path.abspath(p)]
        out.extend(_repoint_refs(old_id, new_id, others))
        print(f'fixindex: 撞號 — {base} 與他機同號（{os.path.basename(siblings[0])}）'
              f'，本機這份改為 {new_id}', file=sys.stderr)
    if renamed:
        _run_index('re-index')
    # 去重保序；改號後 paths 可能含重複（refs 與條目本身）
    return list(dict.fromkeys(out))


# LINKER：BM25 找候選 → token 覆蓋率確認。「被判定為已知」→ append 當證據，不開新檔。
LINK_COVERAGE = float(os.environ.get('FIXINDEX_LINK_COVERAGE', '0.8'))
# 明確領先要求：最佳候選覆蓋率須比第二名高 L​​INK_MARGIN，否則回 None。
# 兩條都達覆蓋率 1.0 表示 query 分不出它們——寧可開新條目也不要掛錯地方。
LINK_MARGIN = float(os.environ.get('FIXINDEX_LINK_MARGIN', '0.15'))


def _path_for_id(fid):
    """依條目 id 回傳 fixes/NNNN-*.md 完整路徑（唯一 4 碼前綴）。找不到回傳 None。"""
    files = sorted(_glob.glob(os.path.join(FIXINDEX_DIR, f'{fid}-*.md')))
    return files[0] if files else None


def find_related(query, etype='defect'):
    """LINKER：retrieve-then-verify。BM25 只負責找候選，命中與否由 query token
    被候選條目覆蓋的比例（絕對量，0..1）決定。

    回傳 (fid, coverage) 或 None。不用「top 對次高的分數 ratio」：ratio 衡量的是
    分數分佈的形狀（top 有多突出），不是 query 與條目的匹配程度。實測 509 條真實
    語料，複述既有條目（最該收容）ratio=1.04、孤立罕見詞（最不該收容）ratio=1.04
    —— 兩端同值，零鑑別力。同一組樣本的覆蓋率則是 1.0 / 0.71（相近但不同案）/
    0.13（新主題）/ 0.0（孤立詞），乾淨分離，且不隨語料大小漂移。
    回放表結論（tie-break 與 margin 的由來）：門檻 0.7→1.0，自連/誤連結果不動；但兩條
    覆蓋率同為 1.0 時任取第一會約 40% 誤連。故 (a) 覆蓋率同位改用 BM25 raw score 當第二
    排序鍵，(b) 加明確領先——最佳覆蓋率須比第二名高 FIXINDEX_LINK_MARGIN（預設 0.15），
    否則回 None（寧可開新條目也不要掛錯地方）。單一候選或第二名未達門檻時跳過 margin。
    檢索掛掉 → 回 None（不拒寫）。"""
    if not query or not query.strip():
        return None
    try:
        import fxsearch as X
        qt = set(X.tokenize(query))
        if not qt:
            return None
        entries = X.build_entries(FIXINDEX_DIR)
        if etype:
            entries = [e for e in entries if e['type'] == etype]
        if not entries:
            return None
        cands = []
        for i, score in X.BM25Engine(entries).search(query, limit=5):
            cov = len(qt & set(entries[i]['tokens'])) / len(qt)
            cands.append((entries[i], score, cov))
        if not cands:
            return None
        # 排序：先覆蓋率降冪；同位用 BM25 raw score 降冪（tie-break，score 不再丟棄）。
        cands.sort(key=lambda c: (c[2], c[1]), reverse=True)
        best = cands[0]
        # 明確領先要求：只有一個候選、或第二名未達門檻（不成競爭）時跳過 margin 檢查。
        second = cands[1] if len(cands) > 1 else None
        if second is not None and second[2] >= LINK_COVERAGE \
                and (best[2] - second[2]) < LINK_MARGIN:
            return None
        if best[2] < LINK_COVERAGE:
            return None
        return (best[0]['file'].split('-', 1)[0], round(best[2], 2))
    except Exception:
        return None


_SLUG_STOP = {
    'the', 'and', 'for', 'with', 'not', 'but', 'use', 'using', 'this', 'that',
    'from', 'into', 'are', 'was', 'has', 'had', 'its', 'all', 'any', 'one',
    'two', 'out', 'new', 'old', 'via', 'per', 'than', 'then', 'when', 'only',
    'also', 'have', 'been', 'will', 'can', 'does', 'did', 'get', 'got', 'set',
    'see', 'let', 'you', 'its',
}


def _slug_extra(*parts):
    """把 fi 欄位（可能是 str 或 list）攤平成一段文字餵給 _mine_ascii。"""
    buf = []
    for p in parts:
        if isinstance(p, (list, tuple)):
            buf.extend(str(x) for x in p)
        elif p:
            buf.append(str(p))
    return ' '.join(buf)


def _mine_ascii(text, want=4):
    """從內文挖 ASCII 技術詞湊 slug（全中文標題塌成空字串時的第一順位回退）。"""
    seen, picked = set(), []
    for w in re.findall(r'[A-Za-z][A-Za-z0-9_.-]{2,}', text or ''):
        w = w.strip('.-_').lower()
        if len(w) < 3 or w in _SLUG_STOP or w in seen:
            continue
        seen.add(w)
        picked.append(w)
        if len(picked) >= want:
            break
    return re.sub(r'[^a-z0-9]+', '-', '-'.join(picked)).strip('-')[:60]


def slugify(text, fallback='untitled', extra=''):
    import unicodedata
    s = unicodedata.normalize('NFKD', text.lower())
    out = re.sub(r'[^a-z0-9]+', '-', s).strip('-')[:60]
    if not out and extra:
        # 標題全中文 → 先從內文（SYMPTOM/ROOT/FIX 或 CONTEXT/INSIGHT…）挖技術詞，
        # 比 fallback='insight' 這種通用字有語意，也不會撞成同名。
        out = _mine_ascii(extra)
        if out:
            print(f'fixindex: 標題無 ASCII，slug 取自內文技術詞: {out!r}', file=sys.stderr)
    if not out:
        # 全中文/全符號 title 會塌成空字串 → 檔名變 NNNN-.md，索引與檔名都認不出內容。
        # bash 端 slugify() 對此直接 die；python 端走 fi 管線不能中斷寫入（內容已備妥），
        # 因此退回 fallback，並在 stderr 留痕讓呼叫者知道 slug 沒有語意。
        print(f'fixindex: slug normalized to empty, falling back to {fallback!r} (got: {text!r})',
              file=sys.stderr)
        out = fallback
    if '-' not in out:
        # 單詞 slug 會走 find_domain_file_auto 的 ① 精確匹配分支——該分支無「唯一才採用」
        # 守衛，只要 title/symptom 出現該詞就命中，於是條目變成恆命中黑洞（0619/0641）。
        # 中文標題被 NFKD 剝到只剩一個英文詞時最常發生。補一個尾綴讓它降級到 ② prefix
        # 分支：那條有 len(g2)==1 守衛，且 doctor check 10 會盯。
        print(f'fixindex: slug {out!r} 是單詞，補成 {out}-note 以免變成路由黑洞；'
              f'要語意更好的 slug 請用 `fixindex fi <slug> --new`', file=sys.stderr)
        return f'{out}-note'
    return out


def _title_tokens(text):
    """Split title into tokens (reuse fxsearch.tokenize for CJK awareness)."""
    try:
        import fxsearch
        return set(fxsearch.tokenize(text))
    except Exception:
        norm = re.sub(r'[\s，。,.!?、:：;；()（）\[\]\{\}"\'`~\-—]+', '', text.lower())
        return {norm}


def _word_tokens(text):
    """Split into lowercase word tokens for domain matching (ignore short reads)."""
    toks = [t.lower() for t in re.split(r'[\s，。,.!?、:：;；()（）\[\]\{\}"\'`~\-—/]+', text)
            if len(t.strip()) >= 3]
    # 1099：複合標記（pure-read、Bash）不是領域名。整份代碼庫沒有任何
    # NNNN-Bash.md，但舊規則下「Bash」可同分吸進 9907-bash.md（admin 桶，
    # 10-26 實測連兩次）；純中文 title 在 ② 之下也會因唯一命中同一個桶。
    # 1099 追加：工具名本身（fixindex、fxauto）不是領域名，但只有「純工具名」才算——
    # 'fixindex-fi-append' 帶具體後綴，是指向領域的詞，照舊讓 ① 精確命中。
    generic = {'bash', 'read', 'pure', 'tool', 'hook', 'file', 'test', 'error',
               'grep', 'jq', 'git'}
    low = text.lower()
    for name in ('fixindex', 'fxauto'):
        if (re.search(r'(?<![\w-])' + name + r'(?![\w-])', low)
                or re.search(r'(?<![\w-])' + name + r'-(?!fi\b|dc\b|dcq\b|hook\b|store\b)', low)):
            generic.add(name)
    specific = [t for t in toks if t not in generic]
    return specific or toks


def find_domain_file_auto(title, symps, etype='defect', slug=None):
    """Graded domain match for the no-arg `fi` pipeline (B1: refuse-to-guess).

    Candidate keywords = tokens drawn from the title + first symptom. A file
    matches ① when a candidate token == its slug exactly, or ② when one is a
    dash-prefix of the other. Only exact/prefix matches are used — substring
    matches are treated as ambiguous and a fresh file is created instead of
    polluting an existing one.

    slug（明示 `SLUG:`）＝呼叫端已決定落點：只認 slug 完全相同的既有檔，不做
    字面 token 猜測。10139：title 的 `llama-server` 切出 `server`，dash-prefix
    命中 0314-server-parser-syntax，明示的新 SLUG 反而被 append 進舊檔。
    """
    if slug:
        # 原樣比對優先：slugify 會把單詞補成 `hermes-note`，但 `SLUG: hermes` 指的是 0001-hermes 桶
        for s in dict.fromkeys([str(slug).strip().lower(), slugify(slug, fallback='fix')]):
            for fp in sorted(_glob.glob(os.path.join(FIXINDEX_DIR, '[0-9]*-' + _glob.escape(s) + '.md'))):
                with open(fp, encoding='utf-8') as f:
                    fm, _ = fxmeta.parse_frontmatter_full(f.read())
                if str(fm.get('type') or 'defect') == etype:
                    return fp
        return None
    title_toks = set(_word_tokens(title))
    cand = list(dict.fromkeys(_word_tokens(title) + (_word_tokens(symps[0]) if symps else [])))
    if not cand:
        return None
    cand_set = set(cand)
    files = sorted(_glob.glob(os.path.join(FIXINDEX_DIR, '[0-9]*.md')))
    g1, g2 = {}, {}
    for fp in files:
        base = os.path.basename(fp)  # NNNN-slug.md
        if '-' not in base[:-3]:
            continue
        _id, slug = base[:-3].split('-', 1)
        try:
            with open(fp, encoding='utf-8') as f:
                txt = f.read()
        except Exception:
            continue
        fm, _ = fxmeta.parse_frontmatter_full(txt)
        if str(fm.get('type') or 'defect') != etype:
            continue
        s = slug.lower()
        # 裸詞 slug（無 `-`，如 0001-hermes 這類刻意領域桶）只認 title 的 token：
        # symptom 順帶一句「父 process 是 hermes gateway」就把整條吸進桶裡（0853，
        # 0001 已中兩次）。多詞 slug 不受影響，維持 title ∪ symptom。
        bare = '-' not in s
        # ② 只靠一個詞撞上多詞 slug 的開頭＝證據太弱：12174 的「session」吸進
        # 11415-session-stop-posttooluse-subagentstop、10139 的 server 吸進
        # 0314-server-parser-syntax。多詞 slug 要至少兩個詞出現在候選詞裡才算。
        slug_hits = sum(1 for w in s.split('-') if w in cand_set)
        for t in set(cand):
            if t == s and (not bare or t in title_toks):
                g1[fp] = g1.get(fp, 0) + 1
            # 短 token（<5 字）不做 dash-prefix 匹配：單詞 slug 常是常見詞
            # （test/fix/git/note…），prefix 命中等同亂猜，污染既有條目
            # （2026-09-05 實例：probe「test probe」被 append 進 0611-test-harness-…）。
            elif len(t) >= 5 and slug_hits >= 2 and (s.startswith(t + '-') or t.startswith(s + '-')):
                g2[fp] = g2.get(fp, 0) + 1
    # ①直接用：取命中 token 最多者（多檔平手時取最多，仍屬 ① 明確匹配）
    if g1:
        return max(g1, key=lambda k: g1[k])
    # ②直接用：僅當單一檔
    if len(g2) == 1:
        return next(iter(g2))
    return None


def _slug_source(root, title, ntok=5):
    """Slug 取材優先 ROOT 而非 title。回傳 (來源字串, kind)。

    title 從首個 symptom 推導，symptom 按定義描述的是現象（錯誤訊息、觀察到的
    表面），於是 slugify 後常變成 `cloudflare-waf-403`、`fixindex-doctor-120-timeout-kill`
    這種「命名錯誤訊息而不命名缺陷」的檔名——只有記得當時錯誤訊息的人搜得到。
    缺陷本身寫在 ROOT，所以 slug 從 ROOT 取前 ntok 個 ascii token。

    kind='root' 取材成功；'title' 沒有 ROOT 可用（未填、'untraced'、全中文被 NFKD
    剝光、token 少於 2 個）；'title-weak' 是 ROOT 有內容但抽不出語意——中文敘述
    夾雜模組名時，抽出來的 ascii token 是零散識別字（9474 產出的
    `shim-yaml-yaml-xml-parsers` 就是），拼起來不成短語。判準：挑中的 token 字元
    總數 < ROOT 的 CJK 字元數，代表敘述主體是中文而 ascii 只是零星專有名詞。
    這種情況沒有機械解——呼叫端（LLM）該自己給 `SLUG:`，所以標記出來讓它知道。

    開頭的純數字 token 一律丟掉：那多半是引用的條目編號或版號，接在檔名的 NNNN-
    前綴後面會變成 `9470-9212-...` 這種雙編號。重複 token 去掉（保序），否則
    ROOT 裡反覆出現的模組名會拼成 `yaml-yaml-xml`。
    """
    root = str(root or '').strip()
    if root and root.lower() != 'untraced':
        flat = unicodedata.normalize('NFKD', root.lower())
        toks = [t for t in re.sub(r'[^a-z0-9]+', ' ', flat).split() if t]
        while toks and toks[0].isdigit():
            toks.pop(0)
        toks = list(dict.fromkeys(toks))
        if len(toks) >= 2:
            picked = toks[:ntok]
            cjk = len(re.findall(r'[\u3400-\u9fff\u3040-\u30ff]', root))
            if cjk and sum(len(t) for t in picked) < cjk:
                return title, 'title-weak'
            return '-'.join(picked), 'root'
    return title, 'title'


def _slug_pick(explicit, root, title, fallback='fix'):
    """決定 slug。`SLUG:` 明示 > ROOT 取材 > title。回傳 (slug, kind)。

    kind='title-weak' 時往 stderr 喊一聲：那代表機械取材抽不出語意，檔名會爛，
    呼叫端重跑時該自己帶 `SLUG:`。只提示不阻斷（寫入永遠比檔名重要）。
    """
    explicit = str(explicit or '').strip()
    if explicit:
        return slugify(explicit, fallback=fallback), 'explicit'
    src, kind = _slug_source(root, title)
    if kind == 'title-weak':
        print('fixindex: ROOT 是中文敘述，slug 只抽到零散識別字 → 退回 title。'
              '重跑時帶 SLUG: <缺陷短語> 自己命名。', file=sys.stderr)
    return slugify(src, fallback=fallback, extra=root), kind


def _derive_title(text, limit=60):
    """從首個 symptom 推標題：先找句號類終止符（。．.！？ 是最理想切點），
    找不到才退回次級斷句符（；;，,、（(【—）；兩輪都無邊界才退回硬切。
    **只要有截斷就補 `…`**（讓截斷肉眼可辨，也給 doctor 正向指紋）——
    原本只有硬切那條路徑補，邊界切不補，導致截斷標題跟完整標題長得一樣。"""
    text = str(text).strip()
    if not text:
        return 'untitled'
    if len(text) <= limit:
        return text
    # 句號類是最理想的切點，必須優先；次級（頓號/逗號/括號/破折號）才是退路。
    # 原本只有次級集合，導致標題切在句中而非句末。
    # 半形 `.` 只有在後面接空白或字串結尾時才算句號。否則會切在
    # 127.0.0.1 / Darwin 25.5 / origin/main..branch / settings.json 這種
    # 路徑、IP、版號、檔名的點上——實測產出「判定本地服務（127.0.0」這種標題。
    # 全形 。．！？ 不會出現在識別碼裡，維持無條件強切。
    cuts_strong = '。．！!？?'
    # 全形冒號放次級：「…的正規做法：細節」切在冒號前正好是主旨。半形 `:` 不收（URL／`key: v`）。
    # 開括號放最末級：切在「X（」只剩主詞，10084／10085 的爛標題就是這樣來的。
    cuts_weak = '；;，,、：—'
    cuts_bracket = '（(【'

    def _is_strong(i):
        c = text[i]
        if c in cuts_strong:
            return True
        if c == '.':
            return i + 1 >= len(text) or text[i + 1].isspace()
        return False

    # 第一輪：句號類，從後往前找 ≤limit 的最長切點
    best = -1
    for i in range(limit - 1, -1, -1):
        if _is_strong(i):
            best = i
            break
    # 第二輪：次級斷句符（僅當第一輪沒找到）
    for cuts in (cuts_weak, cuts_bracket):
        if best >= 0:
            break
        for i in range(limit - 1, -1, -1):
            if text[i] in cuts:
                # 開括號切點太前面（不到一半）＝只剩主詞，寧可硬切保住語意
                if cuts is cuts_weak or i >= limit // 2:
                    best = i
                break
    if best >= 0:
        cut = text[:best + 1].rstrip('；;，,、：（(【—-–—。．.！!？? ')
        # 有丟東西就補 … —— 邊界切以前不補，截斷標題因此無指紋可辨（見上方 docstring）
        return cut if cut == text else cut + '…'
    # 無邊界 → 硬切補 …
    return text[:limit] + '…'


def _unq(item):
    """把 frontmatter block item 還原成裸字串。舊版只 strip 引號不解碼，
    `\\"` 留在值裡再被 _q 跳脫一次 → 每次 fi 反斜線翻倍（0001 長到 8.5MB）。"""
    s = item.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in '"\'':
        try:
            import json, yaml as _y
            return str(json.loads(s) if s[0] == '"' else _y.safe_load(s)).strip()
        except Exception:
            return re.sub(r'\\(.)', r'\1', s[1:-1]).strip()
    return s


def _merge_symptoms(path, new_symps):
    """Append missing symptoms into the file's frontmatter symptoms: list.

    整段置換（非改首行）：只在 frontmatter 區間內操作，吞 flow + block 兩型既有
    項目（hybrid 壞檔正是兩型並存），合併新症狀後以 block list 重寫。flow 內文用
    yaml.safe_load 切分，不用裸 `,`（避免 0001 那種一句被逗號切兩筆的斷句錯誤，
    0454 教訓）。找不到 symptoms: 就 return 不回滾（body 已先 append）。
    """
    import yaml as _yaml
    with open(path, encoding='utf-8') as f:
        lines = f.readlines()
    # 找 frontmatter 邊界：第一個 --- 到第二個 ---，只在區間內操作
    starts = [i for i, ln in enumerate(lines) if ln.strip() == '---']
    if len(starts) < 2:
        return
    a, b = starts[0], starts[1]
    # 找 symptoms: 起始行
    start = None
    for i in range(a + 1, b):
        if re.match(r'^symptoms:', lines[i]):
            start = i
            break
    if start is None:
        return
    headval = lines[start].split(':', 1)[1].strip()
    existing = []
    # flow 內容：先用 yaml 切（退化才用逗號）
    if headval.startswith('[') and headval.endswith(']'):
        inner = headval[1:-1]
        if inner.strip():
            try:
                existing = [str(x).strip() for x in _yaml.safe_load('[' + inner + ']')]
            except Exception:
                existing = [x.strip().strip('"\'') for x in inner.split(',') if x.strip()]
    # block items 一律從 symptoms: 下一行開始掃（純 block 或 hybrid 都吃得到）
    idx = start + 1
    while idx < b:
        li = re.match(r'^\s*-\s+(.*)$', lines[idx])
        if not li:
            break
        existing.append(_unq(li.group(1)))
        idx += 1
    end = idx
    # 去重保序（比對 strip 後值）
    seen = {}
    merged = []
    for v in list(existing) + [s.strip() for s in new_symps]:
        k = v.strip()
        if len(k) > 400 or '\\\\' in k:
            continue  # ponytail: 症狀是一行字；超長/含跳脫殘渣 = 已壞，丟掉不要再放大
        if k and k not in seen:
            seen[k] = True
            merged.append(v)
    # 整段置換為 block list（一律 block，格式定於一尊）
    lines[start:end] = ['symptoms:\n'] + [f'  - {_q(s)}\n' for s in merged]
    with open(path, 'w', encoding='utf-8', newline='\n') as f:
        f.writelines(lines)


def _append_to_file(path, title, symps, root, fix, verify, detail='', trust=None):
    """Append a renumbered §N section to an existing file. NEVER rewrites its
    title (B2); snapshots the original to /tmp first (B3). trust: dict like
    {'evidence': '...'} → writes **State:** verified / **Evidence:** /
    **Last verified:** (today) into the new section (legacy otherwise)."""
    import time, shutil
    with open(path, encoding='utf-8') as f:
        txt = f.read()
    snap = os.path.join(tempfile.gettempdir(),
                        f'fi-undo-{os.path.basename(path)}.{os.getpid()}')
    try:
        shutil.copy(path, snap)
    except Exception:
        snap = None
    secs = [int(m) for m in re.findall(r'^## §(\d+)', txt, re.M)]
    n = (max(secs) + 1) if secs else 1
    lines = [f'## §{n} {title or "記錄"}', '']
    if trust and trust.get('evidence'):
        lines.append('**State:** verified')
        lines.append(f"**Evidence:** {trust['evidence']}")
        lines.append(f'**Last verified:** {datetime.date.today().isoformat()}')
        lines.append('')
    lines.append('**Symptom:** ' + '; '.join(symps))
    lines.append('')
    lines.append('**Root cause:** ' + root)
    lines.append('')
    lines.append('**Fix:** ' + fix)
    lines.append('')
    lines.append('**Verify:** ' + verify)
    lines.append('')
    if detail:
        lines.append(detail)
        lines.append('')
    with open(path, 'a', encoding='utf-8', newline='\n') as f:
        f.write('\n' + '\n'.join(lines) + '\n')
    _merge_symptoms(path, symps)
    _verify_written(path, snap=snap)   # 2d: append 後立即驗合併後 frontmatter，壞則還原快照
    return snap, n



def find_duplicate(title, etype='defect'):
    """Return (fid, overlap_ratio) if an existing title contains ALL tokens of
    the new title (tgt ⊆ ts) or shares >= OVERLAP_THRESHOLD of the existing
    title's tokens (同主題含新語彙 → still supersede).

    Dedup 直覺（對齊 '不記個案'）：新經驗的關鍵詞若都已在某舊條目標題出現過
    （tgt ⊆ ts），或新標題涵蓋舊標題 >= OVERLAP_THRESHOLD 比例的關鍵詞，
    視為重複經驗, 回傳舊條目供 supersede 取代。
    """
    import glob as _glob
    files = sorted(_glob.glob(os.path.join(FIXINDEX_DIR, '[0-9]*.md')))
    tgt = _title_tokens(title)
    if not tgt:
        return None
    best = None
    for fp in files:
        try:
            with open(fp, encoding='utf-8') as f:
                txt = f.read()
        except Exception:
            continue
        fm, _ = fxmeta.parse_frontmatter_full(txt)
        # 同型過濾：insight 與 defect 不互相 supersede（預設 defect）
        if str(fm.get('type') or 'defect') != etype:
            continue
        t = fm.get('title') or os.path.basename(fp)
        ts = _title_tokens(str(t))
        if _dup_fires(ts, tgt):
            overlap = len(tgt & ts) / len(ts)   # 新詞涵蓋舊標題比例
            if best is None or overlap > best[1]:
                best = (os.path.basename(fp).split('-', 1)[0], round(overlap, 2))
    return best


def _verified_on():
    """本機 hostname（去 .local 字尾）+ 本地今天，供 build_entry* 自動蓋章。"""
    host = socket.gethostname()
    if host.endswith('.local'):
        host = host[:-len('.local')]
    return f'{host} {datetime.date.today().isoformat()}'




def _csv_list(value):
    """Comma/whitespace-ish metadata list input → clean list. Empty → []."""
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    return [x.strip() for x in re.split(r'[,，]', str(value or '')) if x.strip()]


def _infer_verification_status(verify, evidence=None, explicit=None):
    """Machine-readable verification state for new defect entries.

    Explicit VERIFICATION-STATUS wins. Otherwise a concrete VERIFY command means
    verified_local; the historical placeholder `verified` without evidence means
    unknown. This avoids manufacturing confidence for entries that only carry a
    template/default word.
    """
    allowed = {'planned', 'implemented_local', 'verified_local', 'deployed_unverified',
               'verified_production', 'failed', 'unknown', 'unverified'}
    if explicit:
        v = str(explicit).strip().lower().replace('-', '_')
        return v if v in allowed else 'unknown'
    v = str(verify or '').strip().lower()
    if v in ('failed', 'fail'):
        return 'failed'
    placeholders = {'', 'verified', 'unverified', 'unknown', 'n/a', 'none'}
    if v and v not in placeholders:
        return 'verified_local'
    if v == 'verified' and str(evidence or '').strip():
        return 'verified_local'
    return 'unknown'


def build_entry(fid, title, symptoms, root, fix, verify, slug, tags=None, detail='',
                evidence=None, rule='', verification_status=None,
                environment=None):
    """Build a defect entry scaffold. If evidence is non-empty AND verify is
    non-empty, the first section is marked **State:** verified with **Evidence:**
    and **Last verified:** (today, ISO). Otherwise legacy-compatible (no trust
    fields). rule (RULE:) is written into the body so fxsearch/grep can reach it."""
    parts = []
    parts.append('---')
    parts.append(f'id: "{fid}"')
    parts.append(f'slug: {_q(slug)}')
    parts.append(f'title: {_q(title)}')
    tag_items = list(tags or [])
    if tag_items:
        parts.append('tags:\n' + '\n'.join(f'  - {_q(t)}' for t in tag_items))
    parts.append('symptoms:')
    for s in symptoms:
        parts.append(f'  - {_q(s)}')
    parts.append('status: active')
    vstatus = _infer_verification_status(verify, evidence, verification_status)
    parts.append(f'verification_status: {vstatus}')
    env_items = _csv_list(environment)
    if env_items:
        parts.append('environment:')
        for item in env_items:
            parts.append(f'  - {_q(item)}')
    if evidence and str(evidence).strip():
        parts.append('evidence:')
        parts.append(f'  - {_q(str(evidence).strip())}')
    parts.append('supersedes: []')
    parts.append('related: []')
    parts.append(f'verified_on: {_verified_on()}')
    parts.append('---')
    parts.append('')
    parts.append(f'# {fid} {title}')
    parts.append('')
    parts.append('## §1 Symptom')
    parts.append('')
    parts.append('; '.join(symptoms))
    parts.append('')
    parts.append('## §2 Root cause')
    parts.append('')
    parts.append(root)
    parts.append('')
    parts.append('## §3 Fix')
    parts.append('')
    parts.append(fix)
    parts.append('')
    parts.append('## §4 Verify')
    parts.append('')
    parts.append(verify)
    if evidence and str(verify or '').strip():
        today = datetime.date.today().isoformat()
        parts.append('')
        parts.append('**State:** verified')
        parts.append(f'**Evidence:** {evidence}')
        parts.append(f'**Last verified:** {today}')
    if rule and rule.strip():
        parts.append('')
        parts.append(f'**Rule:** {rule.strip()}')
    if detail:
        parts.append('')
        parts.append('## §5 詳情')
        parts.append('')
        parts.append(detail)
    return '\n'.join(parts) + '\n'


def _resolve_index_file():
    """FIXINDEX_INDEX 取值：環境早已由呼叫者 export 鎖定者，僅當它與
    FIXINDEX_DIR 同庫（dirname 相同）才沿用，否則一律改算到
    <FIXINDEX_DIR 的上層>/FIX-INDEX.md，防止 shell 全域殘留的 FIXINDEX_INDEX
    把 sandbox re-index 寫進真實庫。"""
    env_index = os.environ.get('FIXINDEX_INDEX')
    if env_index and os.path.dirname(os.path.abspath(env_index)) == os.path.dirname(os.path.abspath(FIXINDEX_DIR)):
        return env_index
    return os.path.join(os.path.dirname(FIXINDEX_DIR), 'FIX-INDEX.md')


def _run_index(cmd, *args):
    """Run a fixindex subcommand bound to THIS FIXINDEX_DIR and its index file
    (so sandbox tests don't leak into the real library). Uses the fixindex
    next to this file. list-arg subprocess（路徑帶空格不炸）。"""
    script = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixindex')
    if not os.path.exists(script):
        script = 'fixindex'  # fall back to PATH
    # Windows 相容：`fixindex` 是 `#!/usr/bin/env bash` 腳本，native Windows Python
    # 的 subprocess CreateProcess 無法直接執行無副檔名的 shell 腳本
    # → OSError: [WinError 193]（不是有效的 Win32 應用程式），中斷 fi 的 re-index 收尾。
    # 用 `bash <script>` 包裝（呼應 .bin/python3 shim 策略）；POSIX 維持原樣直跑。
    launch = ['bash', script] if os.name == 'nt' else [script]
    env = fxsync.child_env(dict(os.environ))
    env['FIXINDEX_DIR'] = FIXINDEX_DIR
    env['FIXINDEX_INDEX'] = _resolve_index_file()
    # bash 子指令（re-index/supersede）只產檔/重建 index，不自己 commit+push；
    # commit/push 統一由 fxauto 結尾單一 _git_commit_push 收（paths 已含 index/old/new）
    # → 修 0171 復發（fxauto 每回合 2 commits：子指令 push + 結尾 push）
    env['FIXINDEX_NO_SYNC'] = '1'
    quiet = not cmd.startswith('re-index')
    if cmd == 're-index':
        # stdout→stderr：「re-indexed: …」混進 fi 的 JSON stdout 會讓呼叫端解析失敗
        # （同 0165 類）；警告仍可見
        return subprocess.run(launch + cmd.split(' ') + list(args), env=env,
                              stdout=sys.stderr)
    if quiet:
        return subprocess.run(launch + cmd.split(' ') + list(args), env=env,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return subprocess.run(launch + cmd.split(' ') + list(args), env=env)


def _landed_missing(txt, expect):
    """回傳 expect 裡「有值卻沒出現在檔案」的欄位名。只比對各值前 24 字（壓空白），
    容忍排版改寫；抓的是整欄被丟（多筆揉一筆、dedup 路徑漏傳 rule 這類靜默丟失）。"""
    flat = re.sub(r'\s+', ' ', txt)
    miss = []
    for k, v in (expect or {}).items():
        v = re.sub(r'\s+', ' ', (v or '').split('\n\n')[0]).strip()
        if k == 'symptom':
            v = v.split(';')[0].strip()
        if v and v[:24] not in flat:
            miss.append(k)
    return miss


LOOP_WINDOW_H = 2


def _loop_warning(probe):
    """advisory（只警告不擋，借鏡 loopbuster 的 FuzzyRepeat）：最近 LOOP_WINDOW_H 小時
    已寫過相近教訓、或 fix-store 有 ≥2 次 Revert → 回傳警告字串，否則 None。
    ponytail: 只比對最近窗內條目的單行相似度 ≥0.6；誤報多再改用 embedding 或調門檻。"""
    try:
        probe = re.sub(r'\s+', ' ', (probe or '').split(';')[0]).strip()[:120]
        if not probe:
            return None
        h = LOOP_WINDOW_H
        top = subprocess.run(['git', '-C', FIXINDEX_DIR, 'rev-parse', '--show-toplevel'],
                             capture_output=True, text=True, timeout=5).stdout.strip()
        if top:
            log = subprocess.run(['git', '-C', top, 'log', f'--since={h}.hours', '--name-only',
                                  '--format=@%s'], capture_output=True, text=True, timeout=10).stdout
            lines = log.splitlines()
            reverts = sum(1 for l in lines if l.startswith('@Revert'))
            recent = {os.path.join(top, l) for l in lines if l.endswith('.md') and not l.startswith('@')}
        else:
            cutoff = time.time() - h * 3600
            reverts = 0
            recent = {q for q in _glob.glob(os.path.join(FIXINDEX_DIR, '*.md'))
                      if os.path.getmtime(q) >= cutoff}
        hits = []
        for q in recent:
            if not os.path.isfile(q):
                continue
            with open(q, encoding='utf-8', errors='replace') as fh:
                cand = [l.strip()[:160] for l in fh.read().splitlines()[:60] if len(l.strip()) > 8]
            if max((difflib.SequenceMatcher(None, probe, l).ratio() for l in cand), default=0) >= 0.6:
                hits.append(os.path.basename(q))
        msgs = []
        if hits:
            msgs.append(f'最近 {h}h 已寫過相近教訓 {sorted(hits)[:5]}：同一件事反覆記＝可能在迴圈，'
                        '先 fixindex find 確認、要改內容用 supersede')
        if reverts >= 2:
            msgs.append(f'fix-store 最近 {h}h 有 {reverts} 次 Revert：寫了又撤在打轉，停下重述假設')
        return '；'.join(msgs) or None
    except Exception:
        return None


def _attach_loop_warning(payload, w):
    """w 必須在寫入「之前」算好（_loop_warning），否則剛寫的這筆會被當成重複。"""
    if w:
        payload['loop_warning'] = w
        print(f'LOOP-WARNING（advisory，仍已寫入）: {w}', file=sys.stderr)


def _expect_defect(fields, append=False):
    keys = ['symptom', 'root', 'fix', 'verify'] + ([] if append else ['rule'])
    return {k: fields.get(k, '') for k in keys}


def _expect_insight(ini):
    return {k: ini.get(k, '') for k in ('context', 'insight', 'implication', 'rule')}


def _verify_written(path, snap=None, expect=None):
    """寫完立刻驗 frontmatter；壞了就還原（append）或刪除（新檔）並非零退出。
    expect（{欄位: 輸入值}）：輸入的每個欄位都要真的落在檔案裡，否則同樣還原＋退出——
    「寫入工具說成功、內容卻被丟」不能 exit 0，否則 agent 只會重寫重記、陷入迴圈。

    硬規則：驗失敗一律在 _run_index / _git_commit_push 之前退出，壞資料不進 index、
    不進 git（「宣告 ≠ 生效」：不能寫完就宣稱成功，要重讀磁碟驗證）。"""
    import shutil as _sh, sys as _sys
    try:
        txt = open(path, encoding='utf-8').read()
        fm, _ = fxmeta.parse_frontmatter_full(txt)
        head = txt.split('---\n')[1]
        yaml_lib = __import__('yaml')
        yaml_lib.safe_load(head)
        if not fm or not str(fm.get('id') or '').strip():
            raise ValueError('frontmatter missing id')
        miss = _landed_missing(txt, expect)
        if miss:
            raise ValueError(f'fields_not_landed: {miss}（輸入有值、檔案裡找不到；已還原）')
    except Exception as e:
        if snap and os.path.exists(snap):
            try:
                _sh.copy(snap, path)      # append 路徑：還原快照
            except Exception:
                pass
        elif os.path.exists(path):
            try:
                os.remove(path)           # 新檔路徑：直接刪
            except Exception:
                pass
        print(json.dumps({'error': 'frontmatter_verify_failed',
                          'file': path, 'detail': str(e)}))
        _sys.exit(1)


def _compress():
    """COMPRESSOR：新寫入的 § 壓成一行 blurb 進 .blurbs.jsonl（fxsearch 用）。
    LLM 在本機 OmniRoute，離線是常態 → 失敗一律吞掉，絕不阻斷寫入。
    逃生門：FIXINDEX_NO_BLURB=1。"""
    if os.environ.get('FIXINDEX_NO_BLURB') == '1':
        return
    blurb = os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fxblurb.py')
    try:
        subprocess.run(['python3', blurb, '--limit=5'],
                       env={**os.environ, 'FIXINDEX_DIR': FIXINDEX_DIR,
                            'FIXINDEX_NO_BLURB': '1'},
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                       timeout=45)
    except Exception:
        pass   # ponytail: 壓縮是加分項，不是寫入前提


# 批次分隔行：一行只有 %%。批次中 _DEFERRED 收集各筆路徑，main 最後一次 commit/push。
BATCH_SEP = re.compile(r'^%%[ \t]*$', re.M)
_DEFERRED = None


def _git_commit_push(paths):
    """Thin wrapper over fxsync.push — 維持 fxauto 既有 JSON 契約。

    committed=<short hash>|None, pushed=bool, git_error=<str>|None。
    git_error 只在 kind ∈ (conflict, fatal) 填（離線不 die：另給 pending_push=True，
    caller 的 git_error 檢查因此不 exit 1）。所有 git 由 fxsync 統一執行。"""
    if _DEFERRED is not None:
        _DEFERRED.extend(paths or [])
        return {'committed': None, 'pushed': False, 'git_error': None, 'deferred': True}
    renames = {}
    res = fxsync.push(FIXINDEX_DIR, paths=paths,
                      after_rebase=lambda ps: resolve_id_collision(ps, renames))
    out = {'committed': res.get('committed'), 'pushed': bool(res.get('pushed')),
           'git_error': None}
    if res.get('kind') in ('conflict', 'fatal'):
        out['git_error'] = res.get('detail') or res.get('reason') or 'sync_push 失敗'
    if res.get('kind') == 'offline':
        out['pending_push'] = True
    if renames:
        # 撞號改號了 → 回報真實路徑。payload.update(out) 會蓋掉原本的 created，
        # 不然 JSON 指向一個已經不存在的檔名。
        out['renamed'] = renames
        for old_p, new_p in renames.items():
            if old_p in (paths or []):
                out['created'] = new_p
    return out


def fix_unpushed_collisions():
    """pull-first 之後補掃：本機未推的新條目若跟他機同號 → 改號並推掉。

    離線裝置這條路徑不會被 push-reject 抓到：離線寫入留下未推 commit，之後
    pull --rebase 把它 replay 上去，兩個 NNNN-*.md 並存（git 不報衝突，檔名不同），
    下一次寫入配的是 max+1 所以自己不撞，卻順手把撞號的舊 commit 一起推上去。
    所以撞號要在 pull 之後、看得到遠端狀態時就掃掉。
    """
    root = fxsync.repo_root(FIXINDEX_DIR)
    if not root or not fxsync.has_upstream(root):
        return
    rc, out, _ = fxsync._run(['git', '-C', root, 'log', '--diff-filter=A',
                              '--name-only', '--pretty=format:', '@{u}..HEAD'])
    if rc != 0:
        return
    fixdir = os.path.realpath(FIXINDEX_DIR)
    cand = []
    for line in (out or '').splitlines():
        line = line.strip()
        if not line.endswith('.md'):
            continue
        full = os.path.join(root, line)
        # 兩邊都 realpath：repo_root 已解 symlink，FIXINDEX_DIR 不一定（macOS 的
        # /tmp → /private/tmp），直接 abspath 比會永遠不相等 → 整個掃描變死碼。
        if os.path.dirname(os.path.realpath(full)) == fixdir and os.path.exists(full):
            cand.append(full)
    if not cand:
        return
    renames = {}
    newpaths = resolve_id_collision(cand, renames)
    if renames:
        fxsync.push(FIXINDEX_DIR, paths=newpaths,
                    message='fixindex: renumber ids colliding with another device')


def _pull_first_if_repo():
    """寫入前 pull-first（fxsync.pull）。sandbox（非 git）→ no-op；離線 → 續跑
    （push 端會留 pending marker）。失敗→回傳錯誤字串（呼叫端中止）。"""
    res = fxsync.pull(FIXINDEX_DIR, after_rebase=fix_unpushed_collisions)
    if not res.get('ok'):
        return res.get('reason') or res.get('stderr') or 'pull-first 失敗'
    return None


def build_entry_insight(fid, title, context, insight, implication, revisit, slug,
                        queries, tags=None, detail='', rule=''):
    """Insight 條目 scaffold：frontmatter 帶 `type: insight`，symptoms=QUERIES（未來查詢句），
    body §1 Context / §2 Insight / §3 Implication / §4 Revisit-when。rule (RULE:)
    寫進 body 供 grep / fxsearch 檢索。"""
    parts = []
    parts.append('---')
    parts.append(f'id: "{fid}"')
    parts.append(f'slug: {_q(slug)}')
    parts.append('type: insight')
    parts.append(f'title: {_q(title)}')
    tag_items = ['insight'] + list(tags or [])
    if tag_items:
        parts.append('tags:\n' + '\n'.join(f'  - {_q(t)}' for t in tag_items))
    parts.append('symptoms:')
    for q in queries:
        parts.append(f'  - {_q(q)}')
    parts.append('status: active')
    parts.append('supersedes: []')
    parts.append('related: []')
    parts.append(f'verified_on: {_verified_on()}')
    parts.append('---')
    parts.append('')
    parts.append(f'# {fid} {title}')
    parts.append('')
    parts.append('## §1 Context')
    parts.append('')
    parts.append(context)
    parts.append('')
    parts.append('## §2 Insight')
    parts.append('')
    parts.append(insight)
    parts.append('')
    parts.append('## §3 Implication')
    parts.append('')
    parts.append(implication)
    parts.append('')
    parts.append('## §4 Revisit-when')
    parts.append('')
    parts.append(revisit)
    if rule and rule.strip():
        parts.append('')
        parts.append(f'**Rule:** {rule.strip()}')
    if detail:
        parts.append('')
        parts.append('## §5 詳情')
        parts.append('')
        parts.append(detail)
    return '\n'.join(parts) + '\n'


def _append_to_file_insight(path, title, context, insight, implication, revisit,
                            queries, detail=''):
    """Insight 版 domain append：§N 用 Context/Insight/Implication/Revisit-when 標籤，
    並把 QUERIES 併入 frontmatter symptoms（未來查詢句可被 find 命中）。"""
    import shutil
    with open(path, encoding='utf-8') as f:
        txt = f.read()
    snap = os.path.join(tempfile.gettempdir(),
                        f'fi-undo-{os.path.basename(path)}.{os.getpid()}')
    try:
        shutil.copy(path, snap)
    except Exception:
        snap = None
    secs = [int(m) for m in re.findall(r'^## §(\d+)', txt, re.M)]
    n = (max(secs) + 1) if secs else 1
    lines = [f'## §{n} {title or "記錄"}', '']
    lines.append('**Context:** ' + context)
    lines.append('')
    lines.append('**Insight:** ' + insight)
    lines.append('')
    lines.append('**Implication:** ' + implication)
    lines.append('')
    lines.append('**Revisit-when:** ' + revisit)
    lines.append('')
    if detail:
        lines.append(detail)
        lines.append('')
    with open(path, 'a', encoding='utf-8', newline='\n') as f:
        f.write('\n' + '\n'.join(lines) + '\n')
    _merge_symptoms(path, queries)
    _verify_written(path, snap=snap)   # 2d: append 後立即驗，壞則還原快照
    return snap, n


# §6a: repeat_eval 訊號的落檔 sink。原本這條提示只印一行 stderr 就丟掉，
# 沒有任何下游消費者——它其實是「這類問題重複夠多次了、該編譯成一條規則」的
# 現成觸發器，落檔才有人能讀回來。
#
# 路徑一律走 FIXINDEX_EVENT_LOG，未設就 no-op：本 repo 是 public 的，
# 不得寫死任何私有路徑。輔助訊號而已，寫檔失敗一律吞掉，不能讓主流程掛掉。
def _emit_repeat_eval_event(hint):
    path = os.environ.get('FIXINDEX_EVENT_LOG')
    if not path or not hint:
        return
    try:
        m = re.match(r'FIXINDEX_REPEAT_EVAL key=(\S+) reason=(\S+) recommendation=(\S+)', hint)
        if not m:
            return
        rec = {'ts': datetime.datetime.now().isoformat(timespec='seconds'),
               'key': m.group(1), 'reason': m.group(2), 'recommendation': m.group(3)}
        with open(path, 'a', encoding='utf-8', newline='\n') as f:
            f.write(json.dumps(rec, ensure_ascii=False) + '\n')
    except Exception:
        pass


# §6: repeat → eval 提示。只在寫入路徑（fi/auto committed）觸發；最多一則。
def repeat_eval_hint(path, title, symps, new_secn=None):
    """Return a hint line
    FIXINDEX_REPEAT_EVAL key=<ID#N> reason=<repeat|failed_outcome> recommendation=...
    or None. Triggers (once):
      - repeat: same domain file already has >=3 sections whose heading tokens
        overlap the incoming title/symptoms >= 50%.
      - failed_outcome: the section being written already has Outcome failed>=2.
    Never mutates; never spawns; at most one line."""
    if not title:
        return None
    base = os.path.basename(path)
    try:
        with open(path, encoding='utf-8') as f:
            txt = f.read()
    except Exception:
        return None
    try:
        import fxsearch
        inc = set(fxsearch.tokenize(title))
        for s in symps:
            inc |= set(fxsearch.tokenize(s))
    except Exception:
        inc = set()
    _, body_start = fxmeta.parse_frontmatter_full(txt)
    similar = 0
    first_reason = None
    for num, heading, body in fxmeta.iter_sections(txt, body_start):
        # repeat: count highly-similar headings
        hs = set()
        try:
            hs = set(fxsearch.tokenize(heading))
        except Exception:
            hs = set()
        if hs and inc and (len(inc & hs) / max(len(hs), 1)) >= 0.5:
            similar += 1
            if similar >= 3 and not first_reason:
                first_reason = f'FIXINDEX_REPEAT_EVAL key={base.split("-", 1)[0]}#{num} reason=repeat recommendation=regression_test'
        # failed_outcome: target section (or any section when appending new)
        if not first_reason and (new_secn is None or num == new_secn):
            _, _, outcome, _ = fxmeta.section_summary(body)
            if outcome.get('failed', 0) >= 2:
                first_reason = f'FIXINDEX_REPEAT_EVAL key={base.split("-", 1)[0]}#{num} reason=failed_outcome recommendation=health_check'
    # 在 return 前發，不是在三個呼叫點各加一次——少三處要同步的地方，
    # 未來新增呼叫點也自動涵蓋。判定邏輯與 stderr 輸出完全沒動。
    _emit_repeat_eval_event(first_reason)
    return first_reason


def _pipeline_insight(ini, detail, mode, tags_arg, defer_commit=False):
    """INSIGHT: pipe 的寫入管線（shadow / dedup-supersede / domain-append / new-file，
    與 defect 管線平行；etype 全帶 insight）。QUERIES → symptoms 供未來查詢。

    回傳 (payload, touched_paths)。defer_commit=False 時各分支結尾自行
    payload.update(_git_commit_push(paths))——單一 commit，行為與 inline 版位元一致。
    """
    title = _derive_title((ini.get('insight') or ini.get('context') or 'untitled').split('\n\n')[0])
    if not title.strip():
        print('INSIGHT or CONTEXT required for insight mode (provide CONTEXT: / INSIGHT:)',
              file=sys.stderr)
        sys.exit(1)
    context = ini.get('context', '')
    insight = ini.get('insight', '')
    impl = ini.get('implication', '')
    revisit = ini.get('revisit-when', '')
    queries = [q.strip() for q in re.split(r'[,，]', ini.get('queries', '')) if q.strip()]
    if not queries:
        queries = [q.strip() for q in insight.split('\n\n') if q.strip()]
    tags = []
    if tags_arg:
        tags = [t.strip() for t in re.split(r'[,，\s]+', tags_arg) if t.strip()]
    # matching symps 用 CONTEXT（對應 defect 的 SYMPTOM 做 domain/dedup 分級）
    symps = [s.strip() for s in context.split(';') if s.strip()] or queries[:1]

    dup = find_duplicate(title, etype='insight')
    if mode == '--shadow':
        payload = {'etype': 'insight',
                   'preview_lines': len(build_entry_insight(
                       next_id(), title, context, insight, impl, revisit, '',
                       queries, tags).split('\n'))}
        payload['dedup'] = {'supersedes': dup[0], 'overlap': round(dup[1], 2)} if dup else None
        return payload, []

    if dup:
        old_id = dup[0]
        with id_lock():
            new_id = next_id(_locked=False)
            slug, _ = _slug_pick(ini.get('slug'), _slug_extra(insight, context, impl), title, fallback='insight')
            entry = build_entry_insight(new_id, title, context, insight, impl, revisit,
                                        slug, queries, tags, detail, rule=ini.get('rule', ''))
            os.makedirs(FIXINDEX_DIR, exist_ok=True)
            import glob as _g
            old_files = sorted(_g.glob(os.path.join(FIXINDEX_DIR, f'{old_id}-*.md')))
            path = os.path.join(FIXINDEX_DIR, f'{new_id}-{slug}.md')
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(entry)
            _verify_written(path, expect=_expect_insight(ini))   # 2d: 寫完即驗，壞檔不進 index/git
        _run_index(f'supersede {old_id} {new_id}')
        payload = {'etype': 'insight', 'created': path, 'dedup': True, 'supersedes': old_id}
        paths = [path, _resolve_index_file()] + old_files
        if not defer_commit:
            payload.update(_git_commit_push(paths))
        return payload, paths

    match = find_domain_file_auto(title, symps, etype='insight', slug=ini.get('slug'))
    if match:
        snap, secn = _append_to_file_insight(match, title, context, insight, impl,
                                             revisit, queries, detail)
        _run_index('re-index')
        payload = {'etype': 'insight', 'appended': os.path.basename(match), 'section': secn,
                   'dedup': False, 'undo': snap}
        paths = [match, _resolve_index_file()]
        if not defer_commit:
            payload.update(_git_commit_push(paths))
        return payload, paths

    # LINKER：BM25 找最相關 insight 條目 → append，不開新檔。
    rel = find_related(title, 'insight')
    if rel:
        ref_id, ref_score = rel
        ref_path = _path_for_id(ref_id)
        if ref_path:
            snap, secn = _append_to_file_insight(ref_path, title, context, insight,
                                                 impl, revisit, queries, detail)
            _run_index('re-index')
            payload = {'etype': 'insight', 'linked': ref_id, 'coverage': round(ref_score, 3),
                       'appended': os.path.basename(ref_path), 'section': secn,
                       'dedup': False, 'undo': snap}
            paths = [ref_path, _resolve_index_file()]
            if not defer_commit:
                payload.update(_git_commit_push(paths))
            return payload, paths

    # INTAKE gate：LINKER 未收容、要開新 insight 條目時才強制回答可泛化。
    _intake_gate(ini.get('rule', ''))
    with id_lock():
        fid = next_id(_locked=False)
        slug, _ = _slug_pick(ini.get('slug'), _slug_extra(insight, context, impl), title, fallback='insight')
        entry = build_entry_insight(fid, title, context, insight, impl, revisit,
                                    slug, queries, tags, detail, rule=ini.get('rule', ''))
        os.makedirs(FIXINDEX_DIR, exist_ok=True)
        path = os.path.join(FIXINDEX_DIR, f'{fid}-{slug}.md')
        with open(path, 'w', encoding='utf-8', newline='\n') as f:
            f.write(entry)
        _verify_written(path, expect=_expect_insight(ini))   # 2d: 寫完即驗
    _run_index('re-index')
    payload = {'etype': 'insight', 'created': path, 'dedup': False}
    paths = [path, _resolve_index_file()]
    if not defer_commit:
        payload.update(_git_commit_push(paths))
    return payload, paths

def _read_entry_section(path, n):
    """讀條目檔中 `## §n ...` 段落內文，頭尾空白去除。檔案不存在或標題不存在回傳空字串。"""
    if not path or not os.path.exists(path):
        return ''
    try:
        with open(path, encoding='utf-8') as f:
            lines = f.read().split('\n')
    except OSError:
        return ''
    start = None
    for i, ln in enumerate(lines):
        if re.match(r'^##\s*§' + str(n) + r'(?:\s|$)', ln.strip()):
            start = i
            break
    if start is None:
        return ''
    end = len(lines)
    for i in range(start + 1, len(lines)):
        if lines[i].lstrip().startswith('## '):
            end = i
            break
    return '\n'.join(lines[start + 1:end]).strip()


def _pipeline_defect(fields, detail, mode, tags_arg, title_override, defer_commit=False):
    """Defect 寫入管線（shadow / dedup-supersede / domain-append / new-file），
    抽自 main() 688-745 行。不含首行容錯推斷與 SYMPTOM required 報錯（留在 main）。

    回傳 (payload, touched_paths)。defer_commit=False 時結尾自行
    payload.update(_git_commit_push(paths))——單一 commit，行為與 inline 版位元一致。
    """
    sympt = fields.get('symptom', '')
    root = fields.get('root', 'untraced')
    fix = fields.get('fix', 'applied')
    verify = fields.get('verify', 'verified')
    evidence = fields.get('evidence', '')
    verification_status = fields.get('verification_status')
    environment = fields.get('environment') or fields.get('env')

    symps = [s.strip() for s in sympt.split(';') if s.strip()]
    if not symps:
        symps = [sympt.strip()]

    if tags_arg:
        tags = [t.strip() for t in re.split(r'[,，\s]+', tags_arg) if t.strip()]
    else:
        tags = []

    # title_override 存在（呼叫端已明示意圖）→ 原樣採用不截斷；否則從首個
    # symptom 走 _derive_title（子句邊界切、找不到補 …，不再硬切 80）
    title = title_override if title_override else _derive_title(symps[0] if symps else 'untitled')
    dup = find_duplicate(title)

    if mode == '--shadow':
        payload = {'preview_lines': len(build_entry(next_id(), title, symps, root, fix, verify, '', tags, '', evidence,
                                verification_status=verification_status, environment=environment).split('\n'))}
        if dup:
            payload['dedup'] = {'supersedes': dup[0], 'overlap': round(dup[1], 2)}
        else:
            payload['dedup'] = None
        return payload, []

    if dup:
        # 去個案化：取代舊條目, 不創重複檔
        old_id = dup[0]
        old_path = os.path.join(FIXINDEX_DIR, f'{old_id}-*.md')
        import glob as _g
        old_files = sorted(_g.glob(old_path))
        old_file = old_files[0] if old_files else None
        old_sec2 = _read_entry_section(old_file, 2) if old_file else ''
        old_sec3 = _read_entry_section(old_file, 3) if old_file else ''
        old_sec4 = _read_entry_section(old_file, 4) if old_file else ''

        # dedup 繼承：沒給的欄位從舊條目繼承（用原始 fields 判斷是否給）
        if 'root' not in fields and old_sec2 and old_sec2 != 'untraced':
            root = old_sec2
        if 'verify' not in fields and old_sec4 and old_sec4 != 'verified':
            verify = old_sec4
        if old_sec3 and old_sec3 != 'applied':
            if 'fix' in fields:
                new_fix = fields.get('fix', 'applied')
                if new_fix and new_fix in old_sec3:
                    fix = old_sec3
                else:
                    fix = old_sec3 + '\n' + new_fix
            else:
                fix = old_sec3

        with id_lock():
            new_id = next_id(_locked=False)
            slug, _slug_kind = _slug_pick(fields.get('slug'), root, title)
            entry = build_entry(new_id, title, symps, root, fix, verify, slug, tags, detail, evidence,
                                rule=fields.get('rule', ''), verification_status=verification_status,
                                environment=environment)
            os.makedirs(FIXINDEX_DIR, exist_ok=True)
            path = os.path.join(FIXINDEX_DIR, f'{new_id}-{slug}.md')
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(entry)
            _verify_written(path, expect=_expect_defect(fields))   # 2d: 寫完即驗，壞檔不進 index/git
        _run_index(f'supersede {old_id} {new_id}')
        payload = {'created': path, 'dedup': True, 'supersedes': old_id}
        paths = [path, _resolve_index_file()] + old_files
        # §6: dedup-supersede 也算「同一 domain 反覆相似故障」——若被取代檔
        # 已有 >=3 相似 section，仍提示（同次最多一則）。
        hint_path = old_files[0] if old_files else path
        hint = repeat_eval_hint(hint_path, title, symps, new_secn=None)
        if hint:
            print(hint, file=sys.stderr)
        if not defer_commit:
            payload.update(_git_commit_push(paths))
        return payload, paths
    else:
        # 無重複 → 先試 domain append（分級匹配，拒猜；不中才建新檔）
        match = find_domain_file_auto(title, symps, slug=fields.get('slug'))
        if match:
            entry_meta = {'evidence': evidence} if (evidence and verify.strip()) else {}
            snap, sec = _append_to_file(match, title, symps, root, fix, verify, detail,
                                        trust=entry_meta)
            _verify_written(match, snap=snap, expect=_expect_defect(fields, append=True))
            _run_index('re-index')
            payload = {'appended': os.path.basename(match), 'section': sec,
                       'dedup': False, 'undo': snap}
            paths = [match, _resolve_index_file()]
            hint = repeat_eval_hint(match, title, symps, new_secn=sec)
            if hint:
                print(hint, file=sys.stderr)
            if not defer_commit:
                payload.update(_git_commit_push(paths))
            return payload, paths
        # LINKER：BM25 找最相關既有條目。「被判定為已知」→ append 當證據，不開新檔。
        rel = find_related(title, 'defect')
        if rel:
            ref_id, ref_score = rel
            ref_path = _path_for_id(ref_id)
            if ref_path:
                entry_meta = {'evidence': evidence} if (evidence and verify.strip()) else {}
                snap, sec = _append_to_file(ref_path, title, symps, root, fix, verify,
                                            detail, trust=entry_meta)
                _verify_written(ref_path, snap=snap, expect=_expect_defect(fields, append=True))
                _run_index('re-index')
                payload = {'linked': ref_id, 'coverage': round(ref_score, 3),
                           'appended': os.path.basename(ref_path), 'section': sec,
                           'dedup': False, 'undo': snap}
                paths = [ref_path, _resolve_index_file()]
                if not defer_commit:
                    payload.update(_git_commit_push(paths))
                return payload, paths
        # INTAKE gate：LINKER 未收容、真正要開新條目前才強制回答可泛化。
        _intake_gate(fields.get('rule', ''))
        with id_lock():
            fid = next_id(_locked=False)
            slug, _slug_kind = _slug_pick(fields.get('slug'), root, title)
            entry = build_entry(fid, title, symps, root, fix, verify, slug, tags, detail,
                                evidence, rule=fields.get('rule', ''),
                                verification_status=verification_status, environment=environment)
            os.makedirs(FIXINDEX_DIR, exist_ok=True)
            path = os.path.join(FIXINDEX_DIR, f'{fid}-{slug}.md')
            with open(path, 'w', encoding='utf-8', newline='\n') as f:
                f.write(entry)
            _verify_written(path, expect=_expect_defect(fields))   # 2d: 寫完即驗
        _run_index('re-index')
        payload = {'created': path, 'dedup': False}
        paths = [path, _resolve_index_file()]
        hint = repeat_eval_hint(path, title, symps, new_secn=1)
        if hint:
            print(hint, file=sys.stderr)
        if not defer_commit:
            payload.update(_git_commit_push(paths))
        return payload, paths


# stdin parser 明確處理的 KEY。自由文字容錯（無 SYMPTOM 時撿首行）必須跳過全部
# 這些行，否則指令欄位會被當成症狀內容：`EVIDENCE: log` 既解析成 Evidence 又被
# 撿成 symptom，KEY 前綴跟著進 title／slug／frontmatter，再補上 untraced／applied
# 填充值（10194 的垃圾 §5）。兩處共用這一份，加新 KEY 只改這裡。
# 未列於此的 KEY 行（如 `NOTE:`）照舊落入 detail_lines 當自由文字，可當 symptom。
RECOGNISED_KEYS = frozenset((
    'symptom', 'root', 'fix', 'verify', 'evidence',          # defect 欄位
    'env', 'environment', 'verification-status',           # memory metadata
    'context', 'insight', 'implication', 'revisit-when',     # insight 欄位
    'queries', 'type',                                       # insight 中介資料
    'slug', 'rule',                                          # 兩者共用
))
KEY_LINE_RE = re.compile(r'^([A-Z][A-Z-]*):')


def main():
    args = sys.argv[1:]
    plerr = _pull_first_if_repo()
    if plerr:
        print(json.dumps({'git_error': plerr, 'committed': None, 'pushed': False}))
        sys.exit(1)
    stdin_text = sys.stdin.read() if not sys.stdin.isatty() else ''
    chunks = [c for c in BATCH_SEP.split(stdin_text) if c.strip()]
    if len(chunks) <= 1:
        return _main_one(args, stdin_text)
    # 批次（/fi 30 秒內收完）：逐筆寫，pull／commit／push 各只做一次。每筆約 10 秒，
    # 其中 pull+push 走網路佔一半，4 筆逐次呼叫要 40 秒以上。
    global _DEFERRED
    _DEFERRED = []
    rc = 0
    for c in chunks:
        try:
            _main_one(args, c)
        except SystemExit as e:
            rc = max(rc, e.code if isinstance(e.code, int) else 1)
    paths = list(dict.fromkeys(_DEFERRED))
    _DEFERRED = None
    out = {'batch': len(chunks), 'committed': None, 'pushed': False, 'git_error': None}
    if '--commit' in args and paths:
        out.update(_git_commit_push(paths))
        if out.get('git_error'):
            rc = max(rc, 1)
    print(json.dumps(out, ensure_ascii=False))
    sys.exit(rc)


def _main_one(args, stdin_text):
    mode = None
    title_override = None
    symptom_arg = None
    fix_arg = None
    tags_arg = None
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--title' and i + 1 < len(args):
            title_override = args[i + 1]
            i += 1
        elif a == '--symptom' and i + 1 < len(args):
            symptom_arg = args[i + 1]
            i += 1
        elif a == '--fix' and i + 1 < len(args):
            fix_arg = args[i + 1]
            i += 1
        elif a == '--tags' and i + 1 < len(args):
            tags_arg = args[i + 1]
            i += 1
        elif a in ('--shadow', '--commit'):
            mode = a
        i += 1
    if not mode:
        print("usage: fxauto.py [--shadow|--commit] [--title T] [--symptom S] [--fix F] [--tags T]", file=sys.stderr)
        sys.exit(1)

    fields = {}
    # flags 是最高優先 baseline
    if symptom_arg:
        fields['symptom'] = symptom_arg
    if fix_arg:
        fields['fix'] = fix_arg
    # D2: stdin 一律讀（即使 flags 齊也不再靜默跳過）：
    #   - KEY 行（SYMPTOM/ROOT/FIX/VERIFY）補進 flags 沒給的欄位
    #   - 非 KEY 行整段保留 → §5 詳情（實測數據/無效嘗試落點）
    detail_lines = []
    insight_fields = {}
    # SLUG: 歸屬它所在的段落（10138：混合 pipe 只有一行 SLUG，defect 與 insight
    # 兩筆共用同一 slug）。insight 鍵出現前的 SLUG 歸 defect，之後歸 insight；
    # 單一型 pipe 在分流時再把另一段的 SLUG 接過來。
    in_insight = False
    # 一次 pipe 只收一筆 defect：第二個 SYMPTOM／defect SLUG 原本被 setdefault／覆寫
    # 揉成「第一筆內容＋最後一筆檔名」，其餘靜默丟失，/fi 因此反覆重記同一教訓。
    n_symptom = n_defect_slug = n_insight_slug = 0
    for raw in stdin_text.splitlines():
        st = raw.strip()
        m = re.match(r'^([A-Z][A-Z-]*):\s*(.+)', st)
        if m:
            k = m.group(1).lower()
            v = m.group(2).strip()
            if k == 'symptom':
                n_symptom += 1
            elif k == 'slug':
                if in_insight:
                    n_insight_slug += 1
                else:
                    n_defect_slug += 1
            if k in ('symptom', 'root', 'fix', 'verify', 'evidence'):
                fields.setdefault(k, v)
            elif k in ('env', 'environment'):
                fields.setdefault('environment', v)
            elif k == 'verification-status':
                fields.setdefault('verification_status', v)
            elif k in ('context', 'insight', 'implication', 'revisit-when'):
                in_insight = True
                # 同一 pipe 多行 INSIGHT: 要累加；原本覆寫只留最後一條（10084／10085 掉了第一條）
                insight_fields[k] = insight_fields[k] + '\n\n' + v if k in insight_fields else v
            elif k in ('queries', 'type'):
                in_insight = True
                insight_fields[k] = v
            elif k == 'slug':
                (insight_fields if in_insight else fields)['slug'] = v
            elif k == 'rule':
                # RULE: 泛化規則 — defect 與 insight 共用
                fields['rule'] = v
                insight_fields['rule'] = v
            else:
                # 未識別的 KEY 行當自由文字。這裡的分支集合必須與
                # RECOGNISED_KEYS 一致，否則自由文字容錯會撿到指令欄位。
                assert k not in RECOGNISED_KEYS, f'RECOGNISED_KEYS 漏了 {k}'
                detail_lines.append(raw)
        elif re.match(r'^[A-Z][A-Z-]*:\s*$', st):
            # 裸 KEY 標籤、無值（如空模板 `SYMPTOM:`/`ROOT:`/`FIX:`/`VERIFY:`）——
            # 不是內容，省略。否則會被掉進 detail_lines 進而誤當 symptom，
            # append 成垃圾 §N 污染既有 entry（0437 被連續污染的根因）。
            continue
        elif st:
            detail_lines.append(raw)
    detail = '\n'.join(detail_lines)
    if n_symptom > 1 or n_defect_slug > 1 or n_insight_slug > 1:
        print(f'MULTI-ENTRY rejected: stdin 有 {n_symptom} 個 SYMPTOM／{n_defect_slug + n_insight_slug} 個 SLUG。'
              '多筆請在每筆之間放一行 %%，一次 pipe 批次寫入、只 commit/push 一次。',
              file=sys.stderr)
        sys.exit(2)

    # --- 三態分流：判定 mixed / insight-only / defect-only ---
    has_insight_key = ('insight' in insight_fields) or (insight_fields.get('type', '').strip().lower() == 'insight')
    has_explicit_symptom = 'symptom' in fields

    if has_insight_key and has_explicit_symptom:
        # 混拆：defect 先寫、insight 後寫、頂層單 commit/push（無名 namespace 併同克哈希）。
        lw = _loop_warning(fields.get('symptom', ''))
        d_payload, d_paths = _pipeline_defect(fields, detail, mode, tags_arg, title_override, defer_commit=True)
        i_payload, i_paths = _pipeline_insight(insight_fields, '', mode, tags_arg, defer_commit=True)
        out = {'mixed': True, 'defect': d_payload, 'insight': i_payload}
        _attach_loop_warning(out, lw)
        if mode == '--commit':
            all_paths = list(dict.fromkeys(d_paths + i_paths))
            out.update(_git_commit_push(all_paths))
            _compress()          # COMPRESSOR：寫入後補 blurb（加分項，失敗吞）
        print(json.dumps(out, ensure_ascii=False))
        if out.get('git_error'):
            sys.exit(1)
        return
    elif has_insight_key:
        if 'slug' in fields:
            insight_fields.setdefault('slug', fields['slug'])
        lw = _loop_warning(insight_fields.get('insight') or insight_fields.get('context', ''))
        payload, _ = _pipeline_insight(insight_fields, detail, mode, tags_arg)
        _attach_loop_warning(payload, lw)
        if mode == '--commit':
            _compress()          # COMPRESSOR：寫入後補 blurb（加分項，失敗吞）
        print(json.dumps(payload, ensure_ascii=False))
        if payload.get('git_error'):
            sys.exit(1)
        return

    # --- 純 defect：先做首行容錯，SYMPTOM 必填 ---
    sympt = fields.get('symptom', '')
    if not sympt:
        # 自由文字容錯：無 SYMPTOM KEY 時，取首行非空、非 KEY 行當 symptom
        for raw in stdin_text.splitlines():
            st = raw.strip()
            if not st:
                continue
            km = KEY_LINE_RE.match(st)
            if km and km.group(1).lower() in RECOGNISED_KEYS:
                continue
            fields.setdefault('symptom', st)
            break
        sympt = fields.get('symptom', '')

    if not sympt:
        print(
            "SYMPTOM required — stdin expects KEY: value lines. Minimal example:\n"
            "  echo 'SYMPTOM: web PUT /soul crashes on NUL path\n"
            "ROOT: os.open raises ValueError, only OSError caught\n"
            "FIX: catch (OSError, ValueError)\n"
            "VERIFY: pytest tests/x.py -q -> N passed' | fixindex auto --tags a,b\n"
            "(or pass --symptom/--fix/--tags flags without stdin)",
            file=sys.stderr,
        )
        sys.exit(1)

    if 'slug' in insight_fields:
        fields.setdefault('slug', insight_fields['slug'])
    lw = _loop_warning(sympt)
    payload, _ = _pipeline_defect(fields, detail, mode, tags_arg, title_override)
    _attach_loop_warning(payload, lw)
    if mode == '--commit':
        _compress()          # COMPRESSOR：寫入後補 blurb（加分項，失敗吞）
    print(json.dumps(payload, ensure_ascii=False))
    if payload.get('git_error'):
        sys.exit(1)
    return


if __name__ == '__main__':
    main()