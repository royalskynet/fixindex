#!/usr/bin/env python3
"""fxsearch.py — BM25 retrieval over fixindex entries with section-level indexing."""
import sys, os, json, re, math, collections, glob

# ── tokenizer ──
# 字典優先的 CJK 分詞（借鏡 claude-mem-lite）:
#   1. 字典詞組整 token（資料庫 → 資料庫）
#   2. 未命中部分 fallback 成疊字 bigram（修復 → 修/修复? 修復）
# 避免逐字 token 導致中文跨字詞召回破碎。
_CJK = r'[\u4e00-\u9fff\u3400-\u4dbf\u3040-\u30ff]'
# 精簡字典：fixindex 常見中文詞彙（可擴充）
CJK_COMPOUNDS = [
    '資料庫','數據庫','資料','數據','接口','函數','函式','變量','變數','元件','組件','模組','模塊',
    '配置','框架','部署','測試','調試','除錯','編譯','緩存','快取','索引','權限','權限','認證','授權',
    '加密','解密','併發','並發','異步','異步','執行緒','執行緒','進程','憑證','網關','監控','日誌','登錄',
    '前端','後端','程式碼','代碼','檔案','文件','專案','項目','修復','修補','重構','優化','升級','降級',
    '報錯','崩潰','超時','逾時','中斷','異常','隔離','發佈','發布','上線','回滾','回退','回退','遷移',
    '記憶體','內存','磁碟','磁盤','存儲','儲存','查詢','搜尋','检索','召回','診斷','症狀','根因','驗證',
    '運行','執行','啟動','重啟','停止','關閉','開啟','透過','啟用','停用','預設','默認','環境','依賴',
    '錯誤','失敗','成功','警告','告警','登入','登出','帳號','密碼','金鑰','序號','版本','分支','合併',
    '提交','推送','拉取','克隆','倉庫','儲存庫','本機','遠端','雲端','伺服器','客户端','客戶端','瀏覽器',
    '手機','終端','命令','指令','腳本','脚本','插件','外掛','介面','綁定','異常','上半年','管道','輪子',
    '方案','架構','設計','記錄','日誌','教程','說明','文件','備份','快照','淨','合規',
]
_CJK_SORTED = sorted(set(CJK_COMPOUNDS), key=len, reverse=True)

# 双語向同義詞（查詢 token → 同義 token 集合），提升中英混記召回。
# 借鏡 claude-mem-lite 的 SYNONYM_MAP 手法，精簡為 fixindex 常見詞。
SYNONYMS = {
    '搜尋': {'搜索','檢索','find','查詢'},
    '搜索': {'搜尋','檢索','find','查詢'},
    '查詢': {'查','搜尋','搜索','find'},
    '記憶體': {'內存','ram','memory'},
    '內存': {'記憶體','ram','memory'},
    '修復': {'修補','修','fix','修復'},
    '修': {'修復','fix','patch'},
    '測試': {'test','測試','驗證'},
    '驗證': {'測試','verify','test'},
    '日誌': {'log','logfile','日記'},
    'log': {'日誌','logfile'},
    '錯誤': {'error','報錯','異常'},
    '報錯': {'error','錯誤','異常'},
    '異常': {'error','例外','報錯'},
    '配置': {'config','設定','設置'},
    'config': {'配置','設定','設置'},
    '權限': {'permission','權限'},
    'permission': {'權限'},
    '異常終止': {'crash','崩潰'},
    '崩潰': {'crash','異常終止'},
    'crash': {'崩潰','異常終止'},
    '診斷': {'diagnose','除錯'},
    '除錯': {'debug','診斷'},
    'debug': {'除錯','診斷'},
}

_CJK_RUN_RE = re.compile('(' + _CJK + '+)|((?:(?!' + _CJK + r')[\w._/@\-:#])+)')
_CJK_DICT_RE = re.compile('|'.join(map(re.escape, _CJK_SORTED)))  # 已按長度降序 → 最長優先

def _cjk_segment(run):
    """字典優先分詞 + bigram fallback，回傳 token list。"""
    toks = []
    i = 0
    n = len(run)
    while i < n:
        m = _CJK_DICT_RE.match(run, i)
        if m:
            toks.append(m.group())
            i = m.end()
        else:
            if i + 1 < n:
                toks.append(run[i:i+2])   # 疊字 bigram
            i += 1
    return toks

def tokenize(text):
    # 一次 finditer 切出 CJK 連續段／英數段；舊版逐字元 re.match 在 15MB 語料上要 70s。
    final = []
    for m in _CJK_RUN_RE.finditer(text):
        if m.group(1):
            final.extend(_cjk_segment(m.group(1)))
        else:
            final.append(m.group(2).lower())
    return [t for t in final if t]

# ── BM25 ──
K1, B = 1.2, 0.75
MIN_PREFIX_LEN = 3

class BM25Engine:
    def __init__(self, docs):
        self.docs = docs
        self.n = len(docs)
        self.dls = [len(d['tokens']) for d in docs]
        self.avgdl = sum(self.dls) / max(self.n, 1)
        self.tfmaps = [collections.Counter(d['tokens']) for d in docs]
        self.df = collections.Counter()
        for tf in self.tfmaps:
            for t in tf:
                self.df[t] += 1

    def idf(self, t):
        df = self.df.get(t, 0)
        return max(0.5, math.log((self.n - df + 0.5) / (df + 0.5) + 1.0))

    def score(self, i, qtoks):
        dl = self.dls[i]
        s = 0.0
        tf = self.tfmaps[i]
        for t in qtoks:
            if len(t) >= MIN_PREFIX_LEN:
                # prefix-fuzzy: query token may be a prefix of (or contain-segment
                # of) a long camelCase doc token like kIOGPU vs
                # kIOGPUCommandBufferCallbackErrorOutOfMemory. Count occ + small bonus.
                occ = sum(1 for dk in tf if len(dk) >= MIN_PREFIX_LEN
                          and (dk.startswith(t) or t.startswith(dk)))
                if occ:
                    f = min(occ, 3)
                    s += self.idf(t) * (f * (K1 + 1)) / (f + K1 * (1 - B + B * dl / max(self.avgdl, 1)))
            if t in tf:
                f = tf[t]
                s += self.idf(t) * (f * (K1 + 1)) / (f + K1 * (1 - B + B * dl / max(self.avgdl, 1)))
            # synonym expansion: any synonym of this query token also scores (×0.7)
            for syn in SYNONYMS.get(t, ()):
                if syn in tf:
                    s += 0.7 * self.idf(syn) * (tf[syn] * (K1 + 1)) / (tf[syn] + K1 * (1 - B + B * dl / max(self.avgdl, 1)))
        return s

    def search(self, query, limit=8):
        qt = set(tokenize(query))
        scores = [(i, self.score(i, qt)) for i in range(self.n)]
        return sorted([(i, s) for i, s in scores if s > 0], key=lambda x: -x[1])[:limit * 2]

    def coverage(self, i, qt):
        """查詢覆蓋率 = Σidf(命中 query token) / Σidf(全部 query token)，值域 [0,1]、跨查詢可比。

        命中判定與 score() 一致：exact `t in tf`、`len(t)>=3` 的 prefix-fuzzy、
        以及 SYNONYMS 展開，任一成立即算命中。僅對最終 top hits 算，不進 score() 主迴圈。"""
        tf = self.tfmaps[i]
        num = 0.0
        for t in qt:
            hit = t in tf
            if not hit and len(t) >= MIN_PREFIX_LEN:
                hit = any(len(dk) >= MIN_PREFIX_LEN
                          and (dk.startswith(t) or t.startswith(dk)) for dk in tf)
            if not hit:
                hit = any(syn in tf for syn in SYNONYMS.get(t, ()))
            if hit:
                num += self.idf(t)
        den = sum(self.idf(t) for t in qt) or 1.0
        return round(num / den, 3)

# ── 可選的語意層（hybrid retrieval）──
#
# 為什麼需要：BM25 是字面比對，中文口語 query 會整個打偏。「壓縮爆掉救不回來」
# 的未知詞被 _cjk_segment 退化成滑動 bigram（縮爆/爆掉/掉救/救不/不回/回來），
# 這些碎片因為稀有反而拿到高 idf，把真正的訊號稀釋掉 —— 該命中的 0573
# （標題「壓縮失敗的錯誤訊息會教你把 reserve 調高」）連前 5 名都進不了。
#
# 反過來，語意層對「本地服務好像死了」這種**已經有明確字面錨點**的 query
# 反而不如 BM25（0574 標題就寫著服務死活，BM25 穩拿第 1，語意排不進前 5）。
#
# 兩者是互補的，不是誰取代誰。實測（1684 sections，2 個 ground truth）：
#   query                BM25   語意   RRF   加權相加
#   壓縮爆掉救不回來      —      1     2     1
#   本地服務好像死了      1      —     1     1
# 所以用加權相加而非 RRF：兩題都拿第 1，且少一個 k 參數。代價是它依賴分數
# 尺度（RRF 的賣點正是不依賴），若日後評估集擴大後發現不穩，換回 RRF 即可。
#
# 這一層是**選配**。沒裝 model2vec / numpy 就自動退回純 BM25，
# fixindex 的零依賴特性不受影響。設 FIXINDEX_SEMANTIC=0 可強制關閉。
SEMANTIC_MODEL = os.environ.get('FIXINDEX_SEMANTIC_MODEL',
                                'minishlab/potion-multilingual-128M')
_SEM_CACHE = None
_SLOT_FD = None
def _cache_dir():
    return os.environ.get('FIXINDEX_CACHE_DIR',
                          os.path.expanduser('~/.cache/fixindex'))


def _take_slot():
    """全機同時最多 N 支語意查詢（每支峰值 ~2GB）；搶不到就退回 BM25。

    2026-10-22 整機當機：子代理併發跑 fixindex，每支 2GB，swap 衝到 27GB。
    flock 在行程結束時自動釋放，不會留死鎖。"""
    global _SLOT_FD
    try:
        import fcntl
        lock = lambda fd: fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except ImportError:  # Windows 沒有 fcntl；msvcrt 鎖同樣在行程結束時釋放
        import msvcrt
        lock = lambda fd: msvcrt.locking(fd, msvcrt.LK_NBLCK, 1)
    slots = int(os.environ.get('FIXINDEX_SEM_SLOTS', '2'))
    os.makedirs(_cache_dir(), exist_ok=True)
    for i in range(slots):
        fd = os.open(os.path.join(_cache_dir(), f'sem-slot-{i}'), os.O_CREAT | os.O_RDWR, 0o644)
        try:
            lock(fd)
            _SLOT_FD = fd
            return True
        except OSError:
            os.close(fd)
    return False


def _semantic_layer():
    """Return (model, numpy) or None when unavailable. Cached per process."""
    global _SEM_CACHE
    if _SEM_CACHE is not None:
        return _SEM_CACHE or None
    if os.environ.get('FIXINDEX_SEMANTIC') == '0':
        _SEM_CACHE = False
        return None
    if not _take_slot():
        _SEM_CACHE = False
        return None
    try:
        # 這些套件的環境警告（urllib3/OpenSSL、tokenizers fork）會噴到 stderr，
        # 污染 CLI 輸出與呼叫它的 hook。檢索工具的 stderr 該只留真錯誤。
        import warnings
        warnings.filterwarnings('ignore')
        os.environ.setdefault('TOKENIZERS_PARALLELISM', 'false')
        import numpy as np
        from model2vec import StaticModel
        _SEM_CACHE = (StaticModel.from_pretrained(SEMANTIC_MODEL), np)
    except Exception:
        # 沒裝套件、模型沒下載、離線 —— 一律安靜退回 BM25，不吵使用者。
        _SEM_CACHE = False
        return None
    return _SEM_CACHE


def _normalize(pairs):
    """把 (idx, score) 清單的分數壓到 0..1，讓兩路可以相加。"""
    if not pairs:
        return {}
    top = max(s for _, s in pairs) or 1.0
    return {i: s / top for i, s in pairs}


def _entry_matrix(model, np, raws):
    """條目向量存磁碟，逐條各自 hash：只有改動的那幾條重算。

    舊版拿「全庫內容的 sha」當單一 key，寫入任何一條就整份失效 —— /fi 一輪
    寫十幾條，每寫一條下一次 find 就要重算全庫（實測 8.7–16s vs 命中 4.4s）。"""
    import hashlib
    hashes = [hashlib.sha1(r.encode()).hexdigest() for r in raws]
    path = os.path.join(_cache_dir(), 'emb-' + re.sub(r'\W', '_', SEMANTIC_MODEL) + '.npz')
    cached = {}
    try:
        with np.load(path) as z:
            old_keys = [str(k) for k in z['keys']]
            old_mat = z['mat']
            if len(old_keys) == len(old_mat):
                cached = {k: old_mat[i] for i, k in enumerate(old_keys)}
    except Exception:
        pass  # 不存在、或還是舊的單一 key 格式 —— 當作全空，這一次全算
    missing = sorted({h: i for i, h in enumerate(hashes) if h not in cached}.values())
    if missing:
        new = model.encode([raws[i] for i in missing], show_progress_bar=False)
        # 空 section 會編出零向量。除以 (norm + eps) 不夠 —— 那是 0/1e-9，
        # 後續 matmul 仍會踩到 divide-by-zero / overflow。零向量要原樣留著。
        norms = np.linalg.norm(new, axis=1, keepdims=True)
        new = (new / np.where(norms < 1e-9, 1.0, norms)).astype(np.float32)
        for j, i in enumerate(missing):
            cached[hashes[i]] = new[j]
    mat = np.stack([cached[h] for h in hashes]).astype(np.float32) if hashes else np.zeros((0, 1), np.float32)
    if missing:
        try:
            os.makedirs(_cache_dir(), exist_ok=True)
            tmp = path + f'.{os.getpid()}.tmp.npz'
            np.savez(tmp, keys=np.array(hashes), mat=mat)
            os.replace(tmp, path)
        except OSError:
            pass
    return mat


def search_hybrid(engine, entries, query, limit=8):
    """BM25 ∪ 語意，各自正規化後等權相加。語意層缺席時等同 bm.search()。"""
    lexical = engine.search(query, limit=limit)
    sem = _semantic_layer()
    if not sem:
        return lexical
    model, np = sem
    try:
        mat = _entry_matrix(model, np, [e['raw'] for e in entries])
        vec = model.encode([query])[0]
        qn = np.linalg.norm(vec)
        vec = vec / (qn if qn >= 1e-9 else 1.0)
        sims = np.nan_to_num(mat @ vec, nan=0.0, posinf=0.0, neginf=0.0)
        semantic = [(int(i), float(sims[i])) for i in np.argsort(-sims)[:limit * 2]]
    except Exception:
        return lexical
    a, b = _normalize(lexical), _normalize(semantic)
    merged = {i: a.get(i, 0.0) + b.get(i, 0.0) for i in set(a) | set(b)}
    return sorted(merged.items(), key=lambda x: -x[1])[:limit * 2]


# ── frontmatter 解析：重用 fxmeta（單一解析權威），不再自造 parse_fm ──
import fxmeta

def _parse_file(fp):
    """Return (fm, body_text). Uses fxmeta's authoritative parser."""
    with open(fp) as f:
        txt = f.read()
    fm, bo = fxmeta.parse_frontmatter_full(txt)
    body = txt[bo:] if bo else txt
    return fm, body

# ── entry builder ──
def build_entries(fixdir):
    blurb_path = os.path.join(fixdir, '.blurbs.jsonl')
    blurbs = {}
    if os.path.exists(blurb_path):
        for line in open(blurb_path):
            try:
                j = json.loads(line)
                blurbs[j['key']] = j
            except:
                pass
    entries = []
    files = sorted(glob.glob(os.path.join(fixdir, '[0-9]*.md')))
    for fp in files:
        fn = os.path.basename(fp)
        fid = fn.split('-', 1)[0]
        fm, body = _parse_file(fp)
        # B1 (WO-2026-09-06)：frontmatter tokens 每檔只算一次，供所有 section 共用。
        # 之前 _build_entry 對每個 ## § section 都重新 tokenize symptoms/tags
        # （0001 有 55 個 section → 55 倍），是語料放大器的來源之一。
        fm_toks = []
        for sx in fm.get('symptoms', []):
            ts = tokenize(sx)
            fm_toks.extend(ts * 3)
        for t in fm.get('tags', []):
            ts = tokenize(t)
            fm_toks.extend(ts * 2)
        # file-level title / first `**Rule:**`（每個 section 共用，取一次即可）
        file_title = str(fm.get('title') or '').strip()
        file_rule = None
        rm = re.search(r'^\*\*Rule:\*\*[ \t]*(.+)$', body, re.M)
        if rm:
            file_rule = rm.group(1).strip()
        # sections
        secs = []
        cur_h = cur_b = ''
        in_sec = False
        for line in body.split('\n'):
            if line.startswith('## §'):
                if in_sec:
                    secs.append((cur_h, cur_b.strip()))
                cur_h = line
                cur_b = line + '\n'
                in_sec = True
            elif in_sec:
                cur_b += line + '\n'
        if in_sec:
            secs.append((cur_h, cur_b.strip()))

        for sn, (hd, cont) in enumerate(secs):
            key = f'{fid}#{sn + 1}'
            m = re.search(r'##\s*§\d+\s+(.+)', hd)
            heading = m.group(1).strip() if m else '(untitled)'
            bi = blurbs.get(key, {})
            entries.append(_build_entry(fid, fn, sn + 1, heading, fm, bi, cont, fm_toks, file_title, file_rule))

        # Fallback: files with frontmatter but no ## § sections (legacy format)
        # get a single whole-body entry so `find` can still reach them.
        if not secs and fm and (fm.get('symptoms') or fm.get('tags') or body.strip()):
            heading = str(fm.get('title') or '(untitled)')
            entries.append(_build_entry(fid, fn, 1, heading, fm, {}, body, fm_toks, file_title, file_rule))
    return entries


def _meta_list(value):
    if isinstance(value, list):
        return [str(x).strip().strip('"\'') for x in value if str(x).strip()]
    if value in (None, ''):
        return []
    return [str(value).strip().strip('"\'')]


def _build_entry(fid, fn, sn, heading, fm, bi, cont, fm_toks=None, file_title=None, file_rule=None):
    toks = []
    # heading 2x
    to = tokenize(heading)
    toks += to + to
    # symptoms 3x + tags 2x：用 build_entries 預算好的 fm_toks（每檔一次），
    # 不再對每個 section 重算（B1）
    if fm_toks is None:
        for sx in fm.get('symptoms', []):
            ts = tokenize(sx)
            toks.extend(ts * 3)
        for t in fm.get('tags', []):
            ts = tokenize(t)
            toks.extend(ts * 2)
    else:
        toks.extend(fm_toks)
    # vocab 1.8x
    for v in bi.get('vocab', []):
        ts = tokenize(v)
        toks.extend(ts)
        toks.extend(ts)
    # blurb 0.8x
    ts = tokenize(bi.get('blurb', ''))
    toks.extend(ts)
    # body 1x
    toks.extend(tokenize(cont))
    # §4: section-level trust metadata (read-only; legacy → unverified)
    state, last, outcome, ev = fxmeta.section_summary(cont)
    return {
        'key': f'{fid}#{sn}',
        'file': fn,
        'section': f'§{sn}',
        'heading': heading,
        'title': file_title or None,
        'rule': file_rule or None,
        'type': str(fm.get('type') or 'defect'),
        'tokens': toks,
        # 原文（未分詞）供可選的語意層做 embedding。BM25 只吃 tokens，
        # 但 embedding 要看得懂句子 —— 餵分詞後的 bigram 碎片會毀掉語意。
        'raw': f"{str(fm.get('title') or '')}\n{heading}\n{cont}"[:2000],
        # trust metadata (may be empty for legacy entries)
        'trust_state': state,
        'last_verified': last,
        'outcome': outcome,
        # file-level status: superseded files rank half and badge [X] (2026-09-22)
        'superseded': str(fm.get('status') or '').strip().startswith('superseded'),
        'supersedes': [str(x).strip().strip('"\'') for x in (fm.get('supersedes') or [])],
        # shrimp-memory borrow: machine-readable verification, environment boundary,
        # and evidence pointers. Missing fields stay unknown/empty for legacy entries.
        'verification_status': str(fm.get('verification_status') or fm.get('verified') or 'unknown'),
        'environment': _meta_list(fm.get('environment') or fm.get('env')),
        'evidence': _meta_list(fm.get('evidence')),
    }


BADGE = {'verified': 'V', 'unverified': 'U', 'stale': 'S', 'blocked': 'B', 'superseded': 'X'}


def _badge(state):
    """One-char trust badge: [V] verified, [U] unverified, [S] stale, [B] blocked, [X] superseded."""
    b = BADGE.get(state, 'U')
    return f'[{b}]'


def _top_for_query(bm, entries, q, limit, preferred_env=None):
    """單一 query 的完整排序流程，回傳 (top, matched_sections)。"""
    results = search_hybrid(bm, entries, q, limit=limit)
    # ponytail: superseded files keep showing (content is still true) but at half score,
    # so the live entry that absorbed them wins the tie.
    env_terms = {x.strip().lower() for x in (preferred_env or '').split(',') if x.strip()}

    def _weighted(i, score):
        e = entries[i]
        factor = 0.5 if e['superseded'] else 1.0
        if str(e.get('verification_status') or '').lower() == 'failed':
            factor *= 0.5
        entry_env = {x.lower() for x in e.get('environment') or []}
        if env_terms and entry_env & env_terms:
            factor *= 1.15
        return score * factor

    results = sorted(((i, _weighted(i, s)) for i, s in results),
                     key=lambda x: -x[1])
    # group by file; a superseded file whose absorber is also in the results is hidden
    # outright (its text now lives in the absorber), otherwise it stays at half score.
    absorbed = {sid for i, _ in results for sid in entries[i]['supersedes']}
    seen = {}
    top = []
    for i, s in results:
        e = entries[i]
        fid = e['file'].split('-', 1)[0]
        if fid in seen or (e['superseded'] and fid in absorbed):
            continue
        seen[fid] = True
        top.append((e, s))
        if len(top) >= limit:
            break
    return top, len(results)


def main():
    if len(sys.argv) < 2:
        print("usage: fxsearch.py <query>... [--limit N] [--all] [--json] [--type defect|insight] [--env ENV]", file=sys.stderr)
        sys.exit(1)
    # Walk flags before positional
    args = sys.argv[1:]
    limit = 8
    json_out = False
    # --spill：兩段式注入（借鏡 MCP resource_link）。預設仍回全文，呼叫端加了才只回 ID＋首行。
    spill = False
    etype = None
    preferred_env = None
    # 多 query：一次呼叫查完整批（/fi 查重一條一條跑，每回合重載模型與索引）。
    queries = []
    i = 0
    while i < len(args):
        a = args[i]
        if a == '--json':
            json_out = True
        elif a == '--limit' and i+1 < len(args):
            limit = int(args[i+1])
            i += 1
        elif a == '--type' and i+1 < len(args):
            etype = args[i+1]
            i += 1
        elif a == '--env' and i+1 < len(args):
            preferred_env = args[i+1]
            i += 1
        elif a == '--queries-file' and i+1 < len(args):
            with open(args[i+1]) as f:
                queries.extend(ln.strip() for ln in f if ln.strip())
            i += 1
        elif a == '--spill':
            spill = True
        elif not a.startswith('--'):
            queries.append(a)
        i += 1
    if not queries:
        print("usage: fxsearch.py <query>... [--queries-file F] [--limit N] [--json] [--type defect|insight] [--env ENV]", file=sys.stderr)
        sys.exit(1)
    q = queries[0]
    fixdir = os.environ.get('FIXINDEX_DIR') or os.path.join(os.path.dirname(os.path.abspath(__file__)), 'fixes')
    entries = build_entries(fixdir)
    if etype:
        entries = [e for e in entries if e['type'] == etype]
    if not entries:
        if json_out:
            print(json.dumps({'query': q, 'hits': []}))
        else:
            print("(no entries)")
        return
    bm = BM25Engine(entries)
    per_query = [(qq,) + _top_for_query(bm, entries, qq, limit, preferred_env) for qq in queries]
    if json_out:
        def _pack(top):
            return [{'key': e['key'], 'file': e['file'], 'section': e['section'],
                     'heading': e['heading'], 'score': round(s, 3),
                     'title': e['title'], 'rule': e['rule'],
                     'trust_state': 'superseded' if e['superseded'] else e['trust_state'],
                     'last_verified': e['last_verified'],
                     'outcome': e['outcome'],
                     'verification_status': e.get('verification_status', 'unknown'),
                     'environment': e.get('environment', []),
                     'evidence': e.get('evidence', [])} for e, s in top]
        if len(per_query) == 1:
            print(json.dumps({'query': q, 'hits': _pack(per_query[0][1])}, ensure_ascii=False))
        else:
            print(json.dumps({'queries': [{'query': qq, 'hits': _pack(top)}
                                          for qq, top, _ in per_query]}, ensure_ascii=False))
        return
    for qq, top, matched in per_query:
        if len(per_query) > 1:
            print(f"## query: {qq}")
        for e, s in top:
            mark = " [ext]" if e['type'] == 'external' else ""
            badge = _badge('superseded' if e['superseded'] else e['trust_state'])
            if spill:
                # 只給定位資訊；要全文用 fixindex show <file>
                print(f"  {e['key']:<8} {badge} {e['file']}  {e['title'][:60]}")
            else:
                print(f"  {e['key']:<8} {badge} {e['section']:<5} ({s:4.2f}){mark}  {e['heading']}")
        if spill:
            print(f"\nmatched {matched} sections; showing top {len(top)}（概略模式：fixindex show <file> 取全文）")
        else:
            print(f"\nmatched {matched} sections; showing top {len(top)}")


if __name__ == '__main__':
    main()