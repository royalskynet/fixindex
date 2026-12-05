# fixindex

> 羽毛級、純檔案的個人 bug 修理日誌 — 症狀 → 解法即時查詢，借鑑 `adr-tools` 風格。
> 往後碰上同樣錯誤，`fixindex find "<錯誤>"` 直接帶你到上次寫的解法，不用重新摸索。

[English](./README.en.md) · 中文

`fixindex` 是約 150 行 `bash` + `ripgrep` 的核心 CLI，配上幾個純 Python 的語意搜尋與自動化工具。**無資料庫、無 daemon、無編輯器外掛**。每個你解過的 bug 進到一個 Markdown 檔 `fixes/NNNN-<slug>.md`，下次同樣錯誤再噴出來，一條命令直達解法。

---

## 快速安裝

安裝程式會把 CLI symlink 進 `~/.local/bin`，並把 `commands/*.md`（`/fi` 斜線指令）link 進 Claude Code config 目錄。

```bash
git clone https://github.com/royalskynet/fixindex.git && cd fixindex
python3 -m pip install -r requirements.txt && ./install.sh
```

前置需求：`bash` 4+ 與 `ripgrep`（macOS 用 `brew install ripgrep`，其他平台用套件管理器）。`install.sh` 會把 `~/.local/bin` 加進 PATH 的提示印出來 —— 記得照做。

請使用目前啟用的 Python 環境（也可先建立並啟用 `.venv`）。`install.sh` 會先檢查 Python／PyYAML，再建立連結，不會自行修改系統 Python 套件。

---

## 這套系統在做什麼

`fixindex` 是一份**技術經驗索引**，不是任務日誌。它的目地是讓「往後編程越來越少彎路」：

- **讀**：撞到錯誤 → `fixindex find` 先查是否解過 → 直接讀解法。
- **寫**：修好一個 defect → 補一條 `## §N` 記錄（症狀優先）→ 下次省下重推時間。
- **自動化**：較大的開發、除錯或重大洞察時自動記錄；也可隨時手打 `fi` 補記。

**判準**：寫不出一句別人會拿來搜尋的 `Symptom`，就不是 entry，是進度報告。`fixindex` 收**可復現、省下工的技術筆記**，不是「做了什麼」的流水帳。

---

## 快速開始（5 分鐘可用）

### 1. 取得 repo

```bash
git clone https://github.com/royalskynet/fixindex.git ~/src/fixindex
cd ~/src/fixindex
```

### 2. 安裝 CLI 與 `/fi` 斜線指令

```bash
python3 -m pip install -r requirements.txt
bash install.sh      # CLI → ~/.local/bin/fixindex；commands/*.md（/fi）→ ${CLAUDE_CONFIG_DIR:-~/.claude}/commands
```

> **只裝 CLI 不算裝完**：`/fi` 是 `commands/fi.md`，沒 link 進 Claude Code config dir 就不存在。隔離的 config（如 `CLAUDE_CONFIG_DIR=~/.deepclaude/config`）要另外列：`FIXINDEX_CLAUDE_DIRS=~/.deepclaude/config bash install.sh`。`fixindex status` 的 ④ commands 段會對缺 `/fi` 發 WARNING。

或手動（只放 CLI，之後仍要自己 link `commands/fi.md`）：

```bash
ln -s "$PWD/fixindex" ~/.local/bin/fixindex      # 最常見：symlink
# 或直接把 repo 加進 PATH：
echo 'export PATH="$HOME/src/fixindex:$PATH"' >> ~/.zshrc
```

> **`~/.local/bin` 已在 PATH？** 先確認：`echo "$PATH" | tr ':' '\n' | grep local/bin`。沒有的話先把 `~/.local/bin` 加進 PATH。

### 3. 設定 runbook 位置（重要）

`fixindex` 資料（你的 fix 檔）放在**你自己的私有 checkout**，不放這個公開 repo。用環境變數指定：

```bash
export FIXINDEX_DIR="$HOME/notes/runbook/fixes"
export FIXINDEX_INDEX="$HOME/notes/runbook/FIX-INDEX.md"
```

把這兩行加進你的 shell profile。**注意三種環境都要設，缺一個就會「看不到你寫的紀錄」**：

| 環境 | 設定位置 | 為什麼 |
|---|---|---|
| 互動 shell（bash/zsh/fish） | `~/.bashrc`、`~/.zshrc` 等 | 你手敲 `fixindex` 時用到 |
| login shell | `~/.zshenv` / `~/.bash_profile` | 某些 agent gateway 從 login shell 起 |
| **agent / daemon 環境** | **agent 自己的 config** 或該 daemon 的 env | 背景服務常不讀你的 rc 檔 —— 這是「紀錄莫名消失」最常見的原因 |

> **不設定會怎樣？** CLI 與工具 fallback 到「目前工作目錄的 `./fixes/`」或 repo 內的 `fixes/`。在錯誤目錄跑 `fixindex new` 會在第二個、沒人會搜的 runbook 裡默默建條目。`find` 從別處也找不到。所以**設定一次，以後忘了它**。

### 4. 驗證安裝

```bash
fixindex help | head
fixindex find "postgres"    # 空結果也正常，表示搜尋管線通（你的 runbook 尚無資料）
```

---

## 檔案結構

一個 fix 檔長這樣（範本見 `fixes/.template.md`）：

```markdown
---
id: 0002
slug: postgres-migrations
title: PostgreSQL migrations / locking / connection pool
tags: [postgres, migrations, locking]
symptoms:
  - "ERROR: deadlock detected"
  - "could not obtain lock on relation"
status: active
supersedes: []
related: []
---
# 0002 postgres-migrations

## §1 ALTER TABLE blocks on long-running transaction
**Symptom:** …
**Root cause:** …
**Fix:** …
**Verify:** …（可重跑的指令 + 期望結果）
**Retrospective:**（選填）為什麼舊解法沒擋住？
```

**關鍵**：frontmatter 的 `symptoms:` 陣列是**搜尋索引** —— 那是 `fixindex find` 真正在掃的東西。把它當成「你將來會在 shell 直接打進去的錯誤訊息字串清單」。`## §N` 內文是給人讀的 runbook。

**domain 分組**：一個 domain 一個檔（`postgres-migrations.md` 收 10 條相關 fix），壓住檔案數但不犧牲粒度 —— 每個 `## §N` 仍可獨立引用。

---

## 命令一覽

| 命令 | 作用 |
|------|------|
| `fixindex find <kw>` | 對 frontmatter `symptoms:` 做語意搜尋（BM25，見下）。第一站。 |
| `fixindex grep <kw>` | 跨所有 fix 檔全文 ripgrep。`find` 沒命中時用。 |
| `fixindex show <id>` | 顯示 `fixes/NNNN-*.md`。 |
| `fixindex list` | 每筆一行摘要。 |
| `fixindex new <slug>` | 配下一個 ID、scaffold 檔案、刷新索引表。 |
| `fixindex re-index` | 重生 `FIX-INDEX.md` 內 `<!-- fixindex:table -->` 區塊。冪等。 |
| `fixindex supersede <old> <new>` | 標記 `<old>` 被 `<new>` 取代，保留檔案。 |
| `fixindex fi` | 從 stdin 補記一條，自動配對 domain。見「寫入」一節。 |
| `fixindex insights [<主題>]` | 只回 insight 型條目（無參數 = 列出全部）。見「記 insight」。 |
| `fixindex rule <ID[#N]> "<lines>"` | 給既有條目補泛化 Rule（預設 #1；已有 Rule → 拒絕覆寫）。 |
| `fixindex prune [--json]` | 唯讀「遺忘候選」報告：無 `**Rule:**` + 單 § + active 的條目（不刪檔）。 |
| `fixindex doctor` | 診斷並修復損壞的 frontmatter。 |
| `fixindex help` | 顯示說明。 |

環境變數：`FIXINDEX_DIR`、`FIXINDEX_INDEX`、`RG`（ripgrep 二進位路徑）。

---

## 寫入：修完 bug 之後

**修好一個 defect 才寫**，不是 phase 完成、任務交付或收工。只診斷沒修也照寫，但明寫「未修」並留下一步 —— 診斷本身就是資產。

### 一行 pipe（唯一主路徑）

```bash
printf 'SYMPTOM: ...\nROOT: ...\nFIX: ...\nVERIFY: <可重跑的驗證命令>' | fixindex fi
```

自由文字也行（`echo '一行症狀' | fixindex fi`）。`fixindex fi`（零參數）自動：dedup/supersede → domain 匹配 append 新 `## §N`（無匹配則建新檔）→ re-index → commit。不要再手動 append `## §N` 或編輯 frontmatter `symptoms:`。

#### 記憶層三節點：INTAKE / COMPRESSOR / LINKER

`fi` 的寫入管線是三個節點串起來的：

- **LINKER（先）** —— retrieve-then-verify：`fxsearch` 的 BM25 找候選，再算「query token 被候選條目覆蓋的比例」。覆蓋率 ≥ `FIXINDEX_LINK_COVERAGE`（預設 0.8）→ 判定為「已知」，把這次個案當證據 append 進該條目成新 `## §N`，**不開新檔、不要求 RULE:**。這是記憶層的「拒絕為已知」。<br>用覆蓋率而非 top/次高的分數 ratio：ratio 衡量的是分數分佈的形狀，不是匹配程度。實測 509 條真實語料，複述既有條目與孤立罕見詞的 ratio 都是 1.04（兩端同值、零鑑別力），同組樣本的覆蓋率則是 1.0 / 0.71 / 0.13 / 0.0，乾淨分離。
- **INTAKE（次）** —— LINKER 沒收容、要開**新**條目時才強制回答泛化問題：`RULE:`（可泛化規則）必填，否則 `exit 1`。個案被 LINKER 收成證據就**不必**寫 `RULE:`，只有真正開新條目才要過閘門。逃生門 `FIXINDEX_NO_GATE=1`。
- **COMPRESSOR（最後）** —— 每次 commit 推進新寫入的 § 給 `fxblurb.py` 壓成一行 blurb 進 `.blurbs.jsonl`（讓語意層/詞彙擴充長得起來）。離線是常態，失敗一律吞掉、**絕不阻斷寫入**；逃生門 `FIXINDEX_NO_BLURB=1`。

RULE: 是一行泛化規則（`RULE: 遇到這類問題先查 X`），寫進 body 供 grep / fxsearch 檢索，也是 `fixindex prune` 判斷「這條值不值得留」的依據。

新 defect 條目會帶三個選填、機器可讀的記憶 metadata：`verification_status`（由具體 `VERIFY:` 推斷為 `verified_local`，空白或占位文字為 `unknown`，也可用 `VERIFICATION-STATUS:` 明示）、`environment`（`ENV: darwin,zsh` 或 `ENVIRONMENT:`，代表適用邊界）、`evidence`（`EVIDENCE:` 的證據指標；只存指令／commit／路徑，不存 transcript）。舊條目缺欄位視為 unknown，不批次回填。

### 記 insight（已固化設計決策）

insight 型條目記「值得留住、但不是 defect 的設計決策/教訓」。用獨立 KEY（`INSIGHT:` 或 `TYPE: insight` 觸發）：

```bash
printf 'CONTEXT: ...\nINSIGHT: ...\nIMPLICATION: ...\nREVISIT-WHEN: ...\nQUERIES: q1, q2' | fixindex fi
```

CONTEXT/INSIGHT/IMPLICATION/REVISIT-WHEN 對應 defect 的 SYMPTOM/ROOT/FIX/VERIFY；`QUERIES` 逗號分隔 → frontmatter `symptoms:`（未來 `fixindex insights` 靠它命中）。insight 與 defect 各走各的 domain/dedup，互不 append、不互相 supersede。

### 指定 domain（向下相容）

```bash
printf 'SYMPTOM: ...\nFIX: ...' | fixindex fi <domain> [--title "..." --tags a,b] [--push]
```

`fi <domain>` 直接 append 到指定 domain；`--new` 強制開新檔；`--push` 自動 git add/commit/push。

### 語意自動配對（`fi` 的 domain 判定）

`fi` 的 domain 匹配是**純確定性**的：優先走 repo 內 `fxsearch.py`（BM25 語意搜尋）找出語意最相近的檔案；`fxsearch` 不可用或沒命中時，退回「任一 domain 詞 whole-word 出現在檔名/title」的子字串比對。**語意判斷由 agent 或 `fxsearch` 承擔，CLI 本身不做語意猜測** —— 這保持工具可靠，也避免把不相關條目誤併。

`fi` 的相似度低於門檻時會**拒絕 append** 並要求 `--new`，防止污染不相關條目。

---

## 語意搜尋（`find` / `fxsearch`）

```
fixindex find <kw>        # 內部呼叫 fxsearch
python3 fxsearch.py <kw>  # 直接呼叫 BM25 引擎
```

`fxsearch.py` 是章節級 BM25 檢索：
- 每個 `## §N` 是獨立檢索單元
- Fields 權重：`symptoms` 3x、`tags` 1.5x、`heading` 2x、`body` 1x
- 支援 CJK 分詞（字典優先 + bigram fallback）
- `--json` 輸出結構化結果，供 agent/hook 消費

```bash
python3 fxsearch.py "wrapped frontmatter"                 # 文字輸出
python3 fxsearch.py --json --limit 3 "wrapped frontmatter" # JSON
python3 fxsearch.py --env darwin,zsh "zsh glob"             # 環境相符加分
```

`verification_status: failed` 的條目降權；`environment` 與 `--env` 有交集時加分。`--json` 會回傳 `verification_status`、`environment`、`evidence`，方便 agent 判斷證據鏈。

### 兩種檢索模式

| 模式 | 依賴 | 適合 |
|---|---|---|
| **零依賴**（預設） | 只要 Python 標準庫 | 錯誤訊息、堆疊、識別碼 —— 有明確字面錨點的 query |
| **Hybrid**（選配） | `model2vec` + `numpy` | 口語、換句話說的 query |

**為什麼要兩種：因為它們會在不同的地方各自全滅。**

BM25 是字面比對。中文口語 query 的未知詞會被分詞退化成滑動 bigram
（「壓縮爆掉救不回來」→ 縮爆/爆掉/掉救/救不/不回/回來），這些碎片因為稀有反而拿到
高 idf，把真正的訊號稀釋掉。反過來，語意層對本來就有字面錨點的 query 又不如 BM25。

在 1684 個 section 上的實測（✅ = 命中該題的正確條目）：

| Query | BM25 | 純語意 | Hybrid |
|---|---|---|---|
| 「壓縮爆掉救不回來」（要 0573） | 前 5 名找不到 | ✅ 第 1 | ✅ **第 1** |
| 「本地服務好像死了」（要 0574） | ✅ 第 1 | 前 5 名找不到 | ✅ **第 1** |

融合方式是**兩路分數各自 max-normalize 後等權相加**，不是 RRF。同一組實測裡
RRF 拿到第 2 / 第 1，加權相加兩題都第 1，而且少一個 `k` 參數要調。代價是加權法
依賴分數尺度（RRF 的賣點正是不依賴），而評估集只有 2 個 ground truth，樣本很小 ——
若你的語料上發現不穩，`search_hybrid()` 換回 RRF 只是幾行。

### 啟用 Hybrid

```bash
pip install model2vec          # numpy 會一併裝上
fixindex find "壓縮爆掉救不回來"  # 首次會下載 ~100MB 模型並快取
```

用的是 `minishlab/potion-multilingual-128M`（101 種語言的靜態 embedding，
CPU 上比一般 sentence-transformer 快約 500 倍）。整份語料的 embedding 只有 1.7 MB。

| 環境變數 | 作用 |
|---|---|
| `FIXINDEX_SEMANTIC=0` | 強制關閉語意層，退回純 BM25 |
| `FIXINDEX_SEMANTIC_MODEL` | 換模型（預設 `minishlab/potion-multilingual-128M`） |

**沒裝也不會壞** —— import 失敗、模型沒下載、離線，一律安靜退回純 BM25，
不噴警告。零依賴仍然是預設路徑。

### 成本，以及該在哪裡關掉它

語意層讓單次查詢多約 **2.9 秒**，幾乎全是模型載入而非計算（1684 篇 embedding
只要 0.1s，query encode 0.002s）。

所以**任何自動召回的 hook 都應該關掉它**。實例：某個 `UserPromptSubmit` hook 給
`fixindex find` 的 timeout 是 8000ms，而 hybrid 實測 7.7s —— 只剩 0.3s 餘裕，
而該 hook 是 fail-open，超時就靜默變成「沒有舊帳」，比報錯更難察覺。把
`FIXINDEX_SEMANTIC: '0'` 放進 hook 的 env 即可（實測降到 3.8s）。

這個分工剛好對上兩條路徑的性質：hook 的 query 是從 prompt 抽出的錯誤訊息，
字面錨點充足，正是 BM25 的主場；語意層是為了救人工打的口語 query。

---

## Python 工具生態

| 工具 | 角色 |
|---|---|
| `fxsearch.py` | 檢索引擎（`find` 的核心）：BM25，選配 hybrid 語意層 |
| `fxmeta.py` | frontmatter 解析/正規化/scan（單一解析權威，不依賴 PyYAML） |
| `fxauto.py` | `fi` 的寫入管線：泛化 INTAKE 閘門 + LINKER（BM25 關聯）+ COMPRESSOR（blurb） |
| `fxblurb.py` | 為每個 § 生成 contextual blurb + 詞彙擴充（產生 `.blurbs.jsonl`，提升中文召回率） |
| `fxprune.py` | 唯讀「遺忘候選」報告（`fixindex prune`，不刪檔） |

所有工具都讀 `FIXINDEX_DIR`。**不設時 fallback 到 repo 自己的 `fixes/`，因此 clone 到任何路徑都能跑**（見「可移植性」）。

---

## 給 LLM coding agent 用（自動化記錄）

安裝對應的 agent snippet，讓 agent 自動查詢與記錄：

```bash
cat agent-snippets/claude.md >> ~/.claude/CLAUDE.md      # Claude Code / 或 agent 的 AGENTS.md
cat agent-snippets/codex.md   >> ~/.codex/AGENTS.md      # Codex
cat agent-snippets/generic.md >> <你的 agent 規則檔>      # 通用
```

### 雙觸發模式

**A. 顯式口令**
- `Fixindex <問題>` → agent 依語意跑 `find / show / grep / new / supersede / list`
- 貼錯誤訊息 / log → `find "<第一條識別串>"`
- **`fi`（單獨一字，無其他內容）** → 補記口令：立刻把剛才的診斷/修復補成一筆。**不要問「要記什麼」** —— 多問一句就破功。

**B. 隱式觸發（省心）**
- 讀：使用者提到「某系統 + 症狀」「壞了/卡住/沉默」或貼 error → 先 `find` 再動手。
- 寫：使用者說「修好了/搞定/記一下」→ append `## §N` + 更新 `symptoms:`。

**建議的自動記錄時機**（節能、按需，不每句都記）：較大的開發、除錯或重大洞察結束時；修好 defect 時；發現可移植的 rule 時。小改動、無技術含量、純敘事不記。

### 三點式 loop（hook 強制版，Claude Code 參考實作）

提示詞觸發靠模型自覺，忙起來會漏。支援 lifecycle hooks 的 agent 可把查/記強制在**三個時點**——不是「每動都查」（太吵）也不是「只 plan 前查」（執行期盲）：

1. **plan 起點**：session 還沒跑過 `find` → 自動以 plan 標題跑 `fixindex insights "<標題>"` 注入命中的已固化洞見；另注入一次性提醒，對 plan 主題＋工具鏈做域級掃雷，並預判高機率踩雷點（外部服務/權限/timeout/stale state）順帶先查
2. **執行期踩雷當下**：同指令指紋已失敗 ≥1 次、正要重試 → hook 直接以上次失敗症狀跑 `fixindex find`，命中條目注入 context 再讓 agent 決定繞路；≥2 次觸發停損
3. **完工收尾**：疑似除錯 session（≥10 次工具呼叫＋error 跡象）未記 → Stop hook 擋下收尾強制補 `fi`；小任務低於門檻靜默

不失敗不觸發，頻率天然有界；plan 前查不到的雷，踩到當下查得到。實作細節與兩個實測坑（PostToolUse 失敗不觸發、hook 內嵌 find 的 timeout 餘裕）見 [`docs/agent-integration.md`](./docs/agent-integration.md) Mode C；權威參考實作在本 repo [`hooks/`](./hooks)（`plan-path-notice.js`、`fi-reminder.sh`），Ether-prompt 僅部署副本。

### 跨 session 經驗回饋（借鏡 microsoft/TokenEconomizer，零 LLM）

[TokenEconomizer](https://github.com/microsoft/TokenEconomizer) 三機制裡兩個搬過來、拿掉 LLM：

- **開場先講常犯坑**（對應 micro-skills）：`fxhot.py` 讀 recall log，近 14 天在 ≥3 個 session 撞到的 T6 已知坑，SessionStart 開場就列出；窗口外沒再撞到就自動退場。
- **迴圈防護**（對應 loop guard，judge 改成確定性規則）：`fixindex-pretool.js` 對最近 20 次工具結果開滑動窗，同一動作同一錯誤出現 3 次、或同檔改 4 次且失敗 ≥5 次（其中重複錯誤占 ≥20%）→ 注入一次轉向；轉向後又卡 → 叫 agent 停手回報。工具結果相隔 >10 分鐘視為換了一輪，窗清空。只提示不擋工具；`FIXINDEX_LOOPGUARD=0` 關閉。門檻固定不自適應：TokenEconomizer 的 envelope 只決定 LLM judge 何時出手，論文沒有它勝過固定門檻的數據；OpenHands StuckDetector、opencode doom_loop、Cline 也都用固定門檻。
- **成效量測**：每次注入後緊接的工具結果寫進 `fixindex-recall-outcome.jsonl`，`fxhot.py --report` 列各注入層的後續成功率。

工具裁剪沒搬：Claude Code 已延遲載入 MCP 工具（只送名稱），可省的量很小。

### 一鍵自動紀錄（`auto` 一鍵直落）

開發/除錯結束想快速記一筆，不需開 stdin。一行版（`auto --symptom`/`--fix`/`--tags`）：

```bash
fixindex auto --commit --title "gateway 401" --symptom "creds exhausted 401" --fix "輪換 token" --tags "hermes,gateway"
```

多行可讀版：

```bash
fixindex auto \
  --title  "hermes gateway 401 / creds exhausted" \
  --symptom "gateway DTNotFound; HMAC signer 回錯; creds 用完 401" \
  --fix    "查 hermes-gateway-debug；輪換 token 後重啟" \
  --tags   "hermes,gateway,401"
```

`--title`/`--symptom`/`--fix`（`--tags` 可省）齊時 → **非互動直落**：不讀 stdin，
直接走 dedup → supersede → re-index 管線並回傳 JSON（`created` / `dedup` /
`supersedes`）。`--title` 未給時以第一個 symptom 為標題。同主題含新語彙
（overlap ≥ 60%）仍會取代舊條目，不重複建檔。

---

## 同步層（git autosync）

寫入命令（`new` / `fi` / `auto` / `re-index` / `supersede` / `doctor --fix`）都是「**先 pull、結尾 commit+push**」的原子落盤：寫入即推送到 remote，壞了可回朔。所有 git 邏輯收斂在 `fxsync.py`（單一同步權威），bash、`fxauto.py`、`fxstatus.py` 都只呼叫它，不各自跑 git。

- **paths-scoped commit**：只 stage 本次命令自己寫過的檔案，不 `add -A`。並發工作各自提交，不會把別人的半成品一起推上去。路徑列不出來就印警告跳過，不掃全庫。
- **雙 commit 防堵**：`FIXINDEX_SYNC_DEPTH` 深度守衛。最外層命令設 `1`；`fxauto.py` 反呼內層 `re-index`/`supersede` subprocess 時 `child_env()` 遞增到 `≥2` → 該層 `pull`/`push` 自動啞。一次 fixture 只產生 1 個 commit（修復前是 2）。
- **逃生門**：`--no-sync`（或環境 `FIXINDEX_NO_SYNC=1`）在 arg list 任意位置剝除並 `export`，整棵處理樹（含 fxauto）集中停用同步。
- **離線分級（不靜默、也不假死）**：push 依 git stderr 分類 —— `offline`（網路不通）→ 不 die：本地 commit 保留，寫 `$root/.git/fixindex-pending-push` marker，印 WARNING 後 exit 0；`conflict` / `fatal` → die 並帶 git 真實 stderr 前 300 字。離線期間 `fixindex status` 一定 FAIL（`pending_push`），網路恢復後**下次任何寫入命令的 pull 前自動補推**（`flush_pending`）並移除 marker。逃生命令 `python3 fxsync.py flush`。

### 狀態與閘門

`fixindex status` 三段：`① index`（FIX-INDEX stale）· `② sync`（ahead/behind/dirty/離線積壓）· `③ lint`（superseded 兩欄空）。`--json` 給單行 JSON（含 `sections.sync.pending_push`）；`--assert-clean` 語意 = **errors 或 `pending_push` 存在 → exit 1**（供 Stop hook 閘門 / CI），把「commit 完沒推就宣告完成」物理擋下。

### 測試隔離（必讀：跑任何測試前先設這個）

測試寫入**必須**與真實 runbook 隔離，否則會重演「E2E 靜默寫入 LOG 並 push」事件。三個相關環境變數：

| 變數 | 語意 | 預設 |
|---|---|---|
| `FIXINDEX_STRICT_DIR=1` | 測試模式開關。`FIXINDEX_DIR` 未顯式設定 → 拒絕一切回退（exit 1），杜絕「忘了設路徑就靜默寫進真庫」。`fxindex`（bash inline）、`fxstatus.py`、`fxauto.py`（`fxsync.strict_dir_guard`）三處都查 | 未設（不開） |
| `FIXINDEX_TEST=1` | 與 `FIXINDEX_STRICT_DIR` 共同構成**測試模式**，觸發 remote 保護（下方的最後一道） | 未設 |
| `FIXINDEX_PROTECTED_REMOTES` | 逗號分隔的 remote URL 子字串名單；測試模式下命中即拒寫（`fatal`） | `royalskynet/fixindex-log`（`fxsync.PROTECTED_REMOTES_DEFAULT`） |

**規則：跑任何 fixindex 測試（e2e / 驗收 / 手動 sandbox）必先 `export FIXINDEX_STRICT_DIR=1`**，並用 `FIXINDEX_DIR`/`FIXINDEX_INDEX` 指到 sandbox（如 `/tmp/.../work/fixes`）。測試模式 + 受保護 remote = 最後一道防線，就算路徑算錯也打不進 LOG。sandbox 範例見 `e2e.py`（repo 根）。

## 可移植性（為什麼「clone 到哪都能跑」）

- `fixindex` CLI 用 `$PWD/fixes` 當預設，repo 內可直接驗證。
- 所有 Python 工具 fallback 到「腳本同目錄的 `fixes/`」，**不硬編任何使用者路徑**（修復前的版本硬編 `/Users/<user>/...`，導致 clone 到別處就壞）。
- 你的真實 runbook 靠 `FIXINDEX_DIR` 指向私有 checkout，與這個公開 repo 分離。
- 本 repo 的 `fixes/[0-9]*.md` 被 `.gitignore` 排除 —— 個人記錄不會誤 commit 進公開 repo。

---

## 環境需求

- `bash` 4+
- `ripgrep`（`brew install ripgrep`）— `find`/`grep` 需要
- `awk`、`find`（macOS/Linux 內建）
- Python 工具與寫入流程需要 `python3`；寫入時的 frontmatter 驗證另需 PyYAML（`requirements.txt`）

CLI 本身是 shell，但部分命令會呼叫 Python。BM25 搜尋只用 Python 標準庫；混合語意層另需選配套件。Hook 測試另需 Node.js。

---

## 故障排除

| 症狀 | 原因 | 解法 |
|---|---|---|
| `fixindex: fixes dir missing: <路徑>` | `FIXINDEX_DIR` 指向的目錄不存在 | `mkdir -p "$FIXINDEX_DIR"` 或修正 env |
| `fixindex find` 空結果、但你確定寫過 | `find` 只搜 frontmatter `symptoms:`，不是全文 | 用 `fixindex grep "<內容細節>"` 全文搜 |
| 記錄「消失」了 | agent/daemon 沒設 `FIXINDEX_DIR`，寫到別處了 | 在 agent 自身環境設 env（見「設定」表格） |
| `fi` 拒絕 append | 相似度低，怕污染 | 用 `--new` 強制開新檔 |
| 找不到 `rg` | ripgrep 未裝 | `brew install ripgrep`，或設 `RG` 指到系統 grep |
| `fi` 誤併到不相關條目 | 舊版語意過寬 | 更新到新版（`fi` 用 fxsearch BM25 + 門檻拒絕） |

---

## 為什麼羽毛級

考慮過其他方案，沒收進來的理由：

- **SQLite / vector DB**：多一個二進位、多一個 daemon。對幾百個 markdown 檔 `ripgrep` 本來就 < 50ms。選配的語意層沒有推翻這條：embedding 是查詢時用一顆 ~30MB 靜態模型當場算的（1684 個 section 共 1.7 MB），不落盤、沒有索引要重建或壞掉，把套件移除就回到純 BM25。
- **編輯器外掛**：綁死一個編輯器。CLI 在任何 terminal 都能用，含 SSH 與 agent 的 `bash` 工具。
- **一個 fix 一個檔（純 adr-tools）**：個人 bug 日誌會炸成幾百個小檔。改用 *domain* 分組壓住檔案數。
- **LLM 自動摘要 / tag**：非確定性。frontmatter 是索引，你手寫一次永遠信它。

## License

MIT — 詳見 [LICENSE](./LICENSE)。

## 致敬

- [npryce/adr-tools](https://github.com/npryce/adr-tools) — 編號 + 自動 index 模式。
- [danluu/post-mortems](https://github.com/danluu/post-mortems) — 證明純 markdown 就夠用。
- [tldr-pages](https://github.com/tldr-pages/tldr) — 把「症狀優先查找」當 UX primitive。