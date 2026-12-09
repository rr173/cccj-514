# versioned_whoosh — 可换版的 Whoosh 维修资料库

把一个已有的 Whoosh 磁盘索引接入一个**可换规则版本**的资料库。资料库对正文
字段的搜索规则（分析器）可以在线切换：切换后，存量手册与新增手册按**同一种
含义**被搜到——不会再出现"同一索引里一半文档按旧规则切词、一半按新规则切词"
的混合状态（即题目中 `MS-19` 被拆开、短语 `"MS-19 meter"` 只能命中新文档的
问题）。

在此基础上，本库还提供**具名修订稿（revision draft）**：校对员从一个完整的
正式提交状态创建稿名唯一的修订稿，在稿内分批增删改、打开固定使用创建时规则的
独立搜索视图；整稿发布时按"原始 / 稿内 / 当前正式"三方内容做无冲突判定，冲突
一次性全部返回，无冲突则把实际变化作为一个正式提交（遵守编辑权分派、镜像只收
一个批次），并具备发布过程崩溃的全有/全无恢复与幂等重放。

## 目录

- `versioned_whoosh/` — 库本体（`Library` 是唯一逻辑入口；`dispatch.py` 为编辑权分派层；`revisions.py` 为具名修订稿层）
- `versioned_whoosh_tests/` — 测试套件（unittest，含子进程崩溃恢复测试；`test_dispatch.py` 覆盖班组交接，`test_revisions.py` 覆盖修订稿与发布崩溃恢复）
- `examples/ms19_demo.py` — 重现题目 MS-19 场景的演示
- `examples/mirror_subscription_demo.py` — 镜像订阅演示
- `examples/shift_handover_demo.py` — 班组交接、迟到改稿明确失败的端到端演示
- `examples/revision_proofread_demo.py` — 修订稿校对、三方冲突与整稿发布的端到端演示

## 运行前提

使用工作区自带的 Whoosh 源码树（`/workspace/src`）。该树在 Python 3.11 下有
三处损坏，已做了最小修复（均为一行导入修正）：

| 文件 | 修复 |
| --- | --- |
| `src/whoosh/reading.py` | `from cached_property import cached_property` → `from functools import cached_property` |
| `src/whoosh/filedb/filewriting.py` | `from build.lib.whoosh.support import unicode` → `from whoosh.compat import text_type as unicode` |
| `src/whoosh/filedb/filepostings.py` | `from whoosh.support import unicode` → `from whoosh.compat import text_type as unicode` |

运行测试与演示：

```bash
PYTHONPATH=/workspace/src:/workspace python3 -m unittest discover -s /workspace/versioned_whoosh_tests -t /workspace
PYTHONPATH=/workspace/src:/workspace python3 /workspace/examples/ms19_demo.py
PYTHONPATH=/workspace/src:/workspace python3 /workspace/examples/shift_handover_demo.py
PYTHONPATH=/workspace/src:/workspace python3 /workspace/examples/revision_proofread_demo.py
```

## API 一览

```python
from versioned_whoosh import Library

# 建库 / 接管已有 Whoosh 索引 / 重开（自动崩溃恢复）
lib = Library.create(root, analyzer, version="v1")
lib = Library.adopt(root, existing_whoosh_dir, version="v1")
lib = Library.open(root)

# 录入：增、改、删，每批一次提交
seq = lib.commit([("add", "manuals/001", "MS-19 meter"),
                  ("update", "manuals/002", "MS 20 gauge"),
                  ("delete", "manuals/003")])
lib.add(doc_id, body); lib.update(doc_id, body); lib.delete(doc_id)
with lib.batch() as b:            # 上下文管理器收集一批
    b.add("a", "body a"); b.delete("b")

# 换版：提交新版本号 + 可持久化（可 pickle）的 Whoosh 分析器
ok = lib.switch_version("v2-hyphen", analyzer)   # True=成功；False=已有另一场换版在进行

# 搜索：打开读视图（固定一份完整已提交内容及其规则版本）
with lib.open_view() as view:
    view.version                   # 该视图使用的规则版本
    view.seq                       # 该视图钉住的提交序号
    r = view.search("MS-19")       # 单词
    r = view.search('"MS-19 meter"')  # 带引号短语
    r.version                      # 结果给出规则版本
    for hit in r.hits:             # 命中的文档编号和正文
        hit.doc_id, hit.body

# 镜像订阅：具名、持久、可断开重连的变更流
sub = lib.subscribe("station-a")          # 新订阅：取得初始清单 + 提交序号
listing = sub.initial_listing()           # InitialListing(seq, [Document(id, body), ...])
sub.confirm_initial()                     # 镜像应用完初始清单后确认（可慢读，期间中心照常提交）
for batch in sub.read_batches(limit=None):  # 按提交顺序返回整批 Batch
    batch.seq                             # 原提交序号
    for change in batch.changes:          # 同批每个编号只出现一次
        change.doc_id, change.body        # body 为 None 即删除标记（change.deleted）
    sub.confirm(batch.seq)                # 确认连续前缀；重复确认不会让进度倒退
lib.subscribe("station-a")                # 同名重连：未确认初始清单则取回原清单，
                                          # 否则从上次确认处继续；未读批次内容不变
lib.drop_subscription("station-a")        # 注销订阅并释放其保留的历史

# 编辑权分派（班组交接）
cred = lib.assign(["manuals/001", "manuals/002"], "night-shift")
#   整组手册交给指定班组，返回凭据 Credential；任一编号不存在则整次失败、原分派不动；
#   再次分派同一编号会签发新凭据，旧凭据对该编号立即失效（即使班组名相同）。
#   分派只改编辑权：不消耗提交序号、不改搜索内容、不产生镜像批次。
result = lib.submit_updates(
    cred, request_no="batch-7",
    updates=[("manuals/001", "新正文 A"), ("manuals/002", "新正文 B")],
)                                         # SubmissionResult(seq, request_no, manual_ids)
#   整批只有在每个编号当前都属于该凭据时才接受，否则整批拒绝、绝不部分写入；
#   一次获准的改稿就是一次普通提交，镜像按原顺序收到一个变更批次。
#   已纳入分派的编号无法再走 add/update/delete/commit 普通入口（抛 EditOwnershipError）；
#   未纳入分派的编号照常使用普通操作。
lib.submit_updates(cred, "batch-7", [...同样正文...])
#   重发同一（凭据, 请求编号）：返回原结果且不再写入，哪怕凭据已失效、段已合并、
#   已做检查点或重开资料库；同凭据同请求编号改投不同正文/编号 -> RequestConflictError；
#   从未成功的请求按当前编辑权重新判定。
lib.current_owner("manuals/001")          # 查询某编号当前持有凭据（无则 None）
lib.owned_manuals(cred)                   # 查询某凭据当前仍持有的编号

# 具名修订稿（校对整稿；"revision" 与 "draft" 两套方法名等价）
draft = lib.create_revision("handbook-2026Q4")   # 稿名库内唯一；从当前完整正式
                                                  # 提交状态创建，记录 base_seq 与
                                                  # 创建时规则版本/分析器
lib.create_draft("handbook-2026Q4")               # 别名
draft.base_seq; draft.base_version                # 创建时正式序号与规则版本标签
draft.content_map()                               # 稿内当前全部 {id: body}
draft.documents(); draft.get_body("manuals/001")

# 分批增加 / 替换 / 删除稿内手册（与正式 commit 同样的操作格式，批内同编号最后
# 操作生效）；稿内编辑只写 drafts/<name>/ 私有状态，不动正式索引与镜像流
draft.add("manuals/004", "safety notice ...")
draft.update("manuals/001", "pump ... proofread")
draft.delete("manuals/003")
draft.commit([("update", "manuals/002", "..."), ("add", "manuals/005", "...")])
with draft.batch() as b:
    b.update("manuals/002", "..."); b.delete("manuals/005")

# 独立稿内搜索视图：硬链接快照稿内索引，使用创建时分析器；打开后后续编辑/发布
# 都不改变该视图的命中与正文（与正式 View 同一套钉住机制）
with draft.open_view() as rview:
    rview.version          # 恒为创建时规则版本标签
    r = rview.search('"MS-19 meter"')
    [(h.doc_id, h.body) for h in r.hits]
draft.search("MS-19")      # 便捷方法：开一个即用即关的稿内视图

lib.get_revision("handbook-2026Q4")    # 重开后取回句柄（别名 get_draft / revision / draft）
lib.list_revisions()                  # 全部稿件句柄（别名 list_drafts / revisions / drafts）
lib.revision_names()

# 整稿发布（也可 draft.publish() / lib.publish_draft(name)）
outcome = lib.publish_revision("handbook-2026Q4")
# outcome.kind:
#   "conflict"   -> outcome.conflicts 为全部冲突，每个是
#                   RevisionConflict(doc_id, original, draft, current)，
#                   内容为 None 表示该侧不存在/已删除；整稿未写，稿件仍 editing
#   "no_change"  -> 没有需要正式改动的编号（全部已等于正式或稿内无变化），
#                   outcome.seq is None，不产生文档提交/镜像批次；稿件关闭
#   "committed"  -> outcome.seq 为唯一正式提交序号；outcome.changes 是该批
#                   实际变化的 Change 元组（只含 C==O 而采用稿内结果的编号）
outcome.conflict_ids                  # 冲突编号元组
lib.revision_publication("handbook-2026Q4")  # 按稿名查询原发布结果（未发布为 None）
lib.revision_status("handbook-2026Q4")        # "editing" / "published"
# 成功发布后稿件关闭编辑（再改抛 RevisionClosedError）；重复申请（含重开后）
# 恒返回原结果：committed 同 seq、no_change 同无变化结果，绝不二次写入/投递。
lib.drop_revision("old-draft")        # 可选：删除稿件及其全部私有状态

# 维护
lib.merge()        # 合并当前代索引段（optimize）
lib.checkpoint()   # 回收所有登记订阅都已确认的历史，再截断 WAL
lib.close()        # 关库；已打开的视图不受影响；订阅进度已落盘，重开可续
```

修订稿发布的三方判定（仅考察**稿内最终内容 D 与创建时原始内容 O 不同**的编号，
编号全集取基线与稿内的并集，因此新建/删除的手册同样参与）：

| 原始 O（创建时） | 稿内 D（最终） | 当前正式 C | 判定 |
| --- | --- | --- | --- |
| 任意 | 与 O 不同 | `C == O` | 采用稿内结果：把 D（正文或删除标记）写入本次正式提交 |
| 任意 | 与 O 不同 | `C == D` | 正式已等于稿内结果，本次不写该编号 |
| 其他 | 其他 | 其他 | 冲突：记入 `(id, O, D, C)`，整稿拒绝 |

实际写入集合（第一行的编号）还要过既有编辑权守卫：其中任一编号当前被分派持有
（不能走普通入口修改）时，整稿抛 `EditOwnershipError` 拒绝。冲突检查先于权检、
权检先于任何持久化意图，拒绝都不留状态、不耗序号、不产生镜像批次。

文档模型固定为：稳定且唯一的字符串 `doc_id`（唯一、存储），以及一个保存原文
的可搜索正文 `body`（存储、带分析器）。字段名可在 `create`/`adopt` 时指定。

## 设计

### 磁盘布局

```
root/
  meta.json        已提交元状态：seq、当前代 gen、规则版本、字段名（临时文件+rename 原子写）
  wal.log          预写日志：每行一条 JSON 记录（batch / switch_begin / switch_commit / assign）
  dispatch.json    编辑权快照：凭据表、编号→凭据持有关系、成功请求的幂等登记（原子写）
  gen_<N>/         每个规则一代一个独立的 Whoosh 索引目录（含 analyzer.pkl 存档）
  snapshots/       读视图的私有快照目录（硬链接复制）
  change_journal/  订阅变更日志：每个改了文档的提交一个 batch_<seq>.json（原子写，可按水位回收）
  subscriptions/   每个具名订阅一个目录：state.json（持久进度）+ initial.json（未确认的初始清单）
  library.lock     进程级 flock，防止同一资料库被打开两次（进程死亡自动释放）
```

### 提交（录入）

`commit` 在写锁内依次：① 向 WAL 追加 batch 记录并 fsync；② 应用到当前代的
Whoosh 索引并提交；③ 若换版进行中，把该批追加到换版追赶队列；④ 推进
`meta.seq` 并原子写 meta。WAL ⊇ 索引 ⊇ meta 的持久化顺序使恢复时只需从
`meta.seq` 之后重放；重放用"先按 doc_id 删、再增"的幂等方式，重复应用无害。
同一批内同一文档的多个操作按"最后操作生效"折叠，批作为整体对新视图原子可见。

### 读视图（搜索）

`open_view` 在写锁内把当前代目录**硬链接复制**为私有快照，再在快照上打开
Whoosh searcher。Whoosh 的段文件不可变、TOC 经临时文件原子替换，因此快照是
稳定的时点拷贝：之后的提交、换版、段合并、甚至旧代目录被删除，都不影响已
打开的视图。视图的命中 = 用该代分析器对同一份可见文档**全新建一份普通
Whoosh 索引**的命中集合（分数与顺序不要求一致）。

### 换版

1. 校验版本号与分析器（必须可 pickle）；同一时刻只处理一场换版，并发请求
   返回 False。
2. 临界区内写 `switch_begin` 日志、创建新代目录（新分析器）、对当前代拍快照。
3. **临界区外**用快照做全量重建索引——此阶段写入者照常提交（追加到追赶队列）。
4. 追赶：把换版期间提交的批重放到新代（按批合并成最终状态后幂等应用）。
5. 切换：短暂持锁，排干队列尾部、提交新代索引、写 `switch_commit` 日志、
   原子更新 meta（gen、版本），此后新视图一律用新规则；旧代目录随后删除。

换版生效前，新视图仍用旧规则且能读到当时已确认的修改；生效后新视图一律用
新规则，包含此前已确认的全部增改删（不漏收、不找回已删手册、不留旧词命中）。
与换版交错的一批写入只按一个完整提交顺序出现：每批要么整体属于旧代（换版
生效前确认），要么整体进入新代（生效后确认），绝不部分按旧版、部分按新版。

### 崩溃恢复（`Library.open`）

1. 读 `meta.json`；读 WAL，截断撕裂的日志尾（未以换行结尾或 JSON 不完整的
   最后一条记录）。
2. 重放 `seq > meta.seq` 的批（幂等）；应用已写日志但 meta 未及的
   `switch_commit`（新代目录完整时）——已确认的换版不回退；随后立即写回
   meta 并 fsync 当前代目录。
3. 删除当前代以外的所有代目录（未确认的换版整体作废，可重新发起）、残留的
   视图快照、TOC 临时文件与写入器临时目录。
4. 截断 WAL、打开当前代索引并自检；此后可继续录入、搜索、合并段。

Whoosh 自身的段文件不可变、TOC 原子替换，崩溃留下的部分段文件不被任何 TOC
引用、自然被忽略并在下次提交时清理；fcntl 写锁随进程死亡自动释放，无残留锁。

### 镜像订阅（具名变更流）

订阅把"中心已提交历史"以可断开重连的方式提供给镜像站点，与搜索视图共用同一套
提交序号，但内容来自独立的持久日志，不依赖 Whoosh 段的存活。

- **初始清单**：`subscribe(name)` 在写锁内对当前代做一次硬链接快照，读出全部
  现行文档（编号、正文）连同当前 `seq` 原子写成 `initial.json` 与 `state.json`。
  清单是内容快照而非段引用，之后的提交、段合并、换版删代都改不到它；确认前以
  同名重连永远取回这一份。
- **变更日志**：每次文档型提交在 WAL 落盘后、索引提交前，把同一批折叠后的操作
  原子写一份 `change_journal/batch_<seq>.json`（20 位定宽序号，文件名即提交顺序）。
  只改搜索规则的换版、段合并、空提交不消耗序号、不产生批次。每个批次带原序号和
  整批结果，批内同一编号只保留最后的正文或删除标记；读取按序号连续返回，不拆批、
  不漏批、不合并相邻批次，未读批次重读内容不变。
- **独立进度**：每个订阅在 `state.json` 里持久化自己的 `confirmed_seq`，
  `confirm` 只进不退（重复确认旧位置是空操作）。两个站可在不同序号初始化，一个
  站暂停不影响另一个站，中心照常提交、合并、检查点。
- **回收**：`checkpoint` 取所有登记订阅 `confirmed_seq` 的最小值为水位，删除水位
  之内的日志批次和已确认的初始清单，实际释放磁盘；落后站点需要的批次一律保留。
  没有订阅时水位为空，行为退化为只截断 WAL。
- **崩溃恢复**：WAL ⊇ 日志的写入顺序使重开时能用 WAL 补回"已确认进 WAL 但日志
  未写完"的批次；超出恢复后 `meta.seq` 的日志文件（其提交未进入恢复历史）整体删除；
  存活日志校验为一段连续前缀，残缺批次（原子写的临时文件）直接清理。已确认的订阅
  进度随原子 `state.json` 保留，未确认初始清单的订阅若丢失清单则报损坏而不是给出
  半截内容；恢复后任何可补收批次都与恢复出的资料库处于同一条提交历史。

### 编辑权分派（班组交接）

分派层（`versioned_whoosh/dispatch.py`，以 mixin 形式挂在 `Library` 上）不另起日志，
而是复用同一条 WAL、同一把写锁和同一套提交序号，因此"分派"和"改稿"天然被串行化成
**一条全序提交历史**，崩溃恢复也复用既有机制。

- **凭据与持有关系**：内存维护三张表——凭据表 `credential_id → {班组, 签发序号}`、
  持有关系 `manual_id → credential_id`、成功请求幂等表
  `(credential_id, request_no) → {指纹, 提交序号, 正文}`。凭据 id 由单调计数器生成
  （`cred-000001` …），每次分派都签发新 id，所以再次分派同一编号即使班组名相同也会
  让旧凭据对该编号失效。
- **分派 `assign`**：写锁内先用当前索引校验每个编号都存在（任一不存在即整体抛
  `UnknownManualError`，不写任何状态，原有分派全部继续有效），再向 WAL 追加一条
  `assign` 记录并 fsync，随后更新持有关系、原子重写 `dispatch.json`。分派不消耗提交
  序号、不动 Whoosh 索引、不产生镜像批次，只改变编辑权。
- **凭据提交 `submit_updates`**：写锁内依次 ① 凭据是否存在；② `(凭据, 请求编号)`
  是否已有成功记录——有则校验指纹，指纹相同直接返回原 `SubmissionResult`（不再写），
  不同抛 `RequestConflictError`，此判断优先于编辑权，故凭据失效后重试仍返回原结果；
  ③ 对批内**每个**编号核对当前持有凭据是否就是本凭据，任一不符即整体抛
  `EditOwnershipError`（先全部核对再写，杜绝部分写入，也不登记失败请求）；
  ④ 全部通过后构造一条带 `credential_id/request_no/fingerprint` 附加字段的普通
  `batch` WAL 记录，走与普通提交完全相同的 `_commit_locked` 路径（WAL → 镜像日志 →
  索引 → 幂等登记 → meta），所以一次获准改稿就是一次正式提交、镜像按原顺序收到一个
  变更批次。
- **普通写入口守卫**：`commit` 在归一化后、写入前调用 `_guard_ordinary_write`，凡命中
  当前持有关系的编号一律抛 `EditOwnershipError`，使已纳入分派的编号无法绕过凭据；
  从未被分派的编号不在持有表中，普通增改删行为与之前完全一致。
- **持久性与崩溃恢复**：写入顺序为 WAL（含 assign 与带凭据的 batch）⊇ dispatch.json
  快照 ⊇ meta。重开时先读 `dispatch.json` 作为基线（检查点截断 WAL 后这是唯一来源），
  再在 WAL 前向重放中把更新的 assign / 凭据 batch 覆盖上去，最后重写快照并截断 WAL。
  于是：已确认的分派与改稿不回退；未应答操作因 WAL 撕裂尾被整体丢弃或整条重放而
  "全有或全无"；恢复出的编辑权、搜索内容、镜像批次对应同一条提交顺序。检查点
  `checkpoint` 在截断 WAL 前先 fsync 快照，保证截断后凭据与幂等登记仍在。
- **请求幂等的范围**：请求编号作用域为"凭据内"。成功请求的指纹同时含编号集合与正文，
  因此改投不同正文或不同编号集合都能被识别为冲突；列表顺序不影响指纹（同一组最终
  正文即同一请求）。失败请求不入库，之后按当下编辑权重新判定。幂等登记随快照持久化，
  故凭据失效、段合并、检查点、重开资料库都不影响"重发返回原结果且不再次写入"。

### 具名修订稿（校对整稿）

修订稿层（`versioned_whoosh/revisions.py`，以 mixin 形式挂在 `Library` 上；
`versioned_whoosh/revision.py`、`versioned_whoosh/drafts.py` 为兼容别名模块）
在不触碰正式历史的前提下提供"从一个完整正式提交状态分叉、可独立编辑与搜索、
最后整稿发布"的工作区。

- **磁盘布局**：每个稿名一个目录 `root/drafts/<name>/`（稿名是安全单路径分量，
  库内唯一；`draft.json` 的存在即登记）：

  ```
  drafts/<name>/
    draft.json        稿件元状态（name/status=editing|published、base_seq、
                      base_version、字段名、edit 版本计数、publication 原结果；
                      临时文件+rename 原子写）
    baseline.json     创建时全部现行手册的 (id, body) 完整原始参照（O）
    analyzer.pkl      创建时正文分析器的 pickle（搜索规则随稿钉住）
    index/            稿内私有 Whoosh 索引：用创建时分析器从 baseline 全新建，
                      之后逐批应用稿内编辑
    edit.log          稿内编辑 JSONL：每行一条 draft_edit 记录（rev + 折叠后 ops），
                      append+fsync，撕裂尾在恢复时截断
    publish.json      发布意图/结果：phase=decided（token + 确切写操作）或
                      phase=committed（seq + 原结果），原子写
    snapshots/        稿内打开视图的硬链接私有快照
  ```

  稿件状态全部自包含在 `drafts/` 下：正式段合并只 optimize 当前代 `gen_*`；
  检查点只回收 `change_journal/`、订阅清单并截断主 `wal.log`、重写 dispatch
  快照；规则换版删除旧 `gen_*` 目录——三者都不读不删 `drafts/`，稿件及其
  baseline、分析器、稿内索引始终存活。

- **创建**：写锁内读取当前正式 searcher 的全部现行文档与当前正文分析器，写
  `analyzer.pkl` 与不可变 `baseline.json`，再用该分析器把 baseline 重建为稿内
  索引（与正式代完全隔离，不共享段文件），最后原子写 `draft.json`。创建失败
  清理半成品目录；崩溃留下的无 `draft.json` 目录在重开时整体清扫，稿名可复用。
- **稿内编辑**：`draft.commit(ops)` 经与正式提交相同的 `_normalize_ops`
  （批内同编号最后操作生效）后，在同一把库写锁内：① 向 `edit.log` 追加记录并
  fsync；② 以"先按 id 删、再增"的幂等方式写入稿内索引并提交、fsync 目录；
  ③ 原子更新 `draft.json` 的 rev。已发布稿件拒绝编辑（`RevisionClosedError`）。
  稿内编辑不消耗正式序号、不写主 WAL、不产生镜像批次。
- **稿内视图**：`draft.open_view()` 在写锁内把稿内索引硬链接复制到
  `drafts/<name>/snapshots/snap_<uuid>/`，再在快照上打开 `View`（version 报
  创建时规则标签）。Whoosh 段不可变、TOC 原子替换，故已打开视图在后续稿内编辑、
  发布、甚至稿件状态变化后都保持打开时的命中与正文；视图关闭即删快照，进程崩溃
  残留的快照在下次恢复时按本进程存活的 `_live_views` 保留、其余清扫。
- **三方判定与发布**：发布在库写锁内一次性完成判定，读三份内容——O 来自
  `baseline.json`，D 来自稿内索引 searcher（删除即缺席），C 来自当前正式
  searcher。只考察 `D != O` 的编号（编号全集为 O∪D，故不存在的手册可参与）：
  `C == O` 进采纳集合 `adopt_ops`（D 为正文则 upsert，D 为 None 则 delete）；
  `C == D` 记为已一致；其余收集为 `RevisionConflict(id, O, D, C)`。有冲突时
  直接返回 `PublishResult(kind="conflict", conflicts=全部)`，不写任何状态。
  无冲突时对 `adopt_ops` 调用既有 `_guard_ordinary_write`（即分派编辑权守卫），
  任一实际要改的编号当前被分派持有则整稿抛 `EditOwnershipError`。
- **一次正式提交**：`adopt_ops` 非空时，先原子写 `publish.json`（phase=decided，
  随机 token + 确切 ops），再构造一条带 `draft_publish=<稿名>`、
  `publish_token=<token>` 附加字段的普通 `batch` WAL 记录，走与普通提交完全
  相同的 `_commit_locked` 路径（主 WAL → 镜像 `batch_<seq>.json` → 正式索引 →
  分派幂等（无）→ meta）。因此发布就是**一个**正式提交，镜像按序收到**一批**
  只含实际采纳变化的 `Batch`；发布写入当前代索引，故正式搜索按**发布时**规则
  命中。提交完成后才把 `draft.json` 置为 published 并写入原结果、把
  `publish.json` 置为 committed。`adopt_ops` 为空时直接原子记录
  `kind="no_change"` 结果，不调用提交路径。
- **幂等查询**：`draft.json.publication` 与 `publish.json.result` 持久保存原
  `PublishResult`（committed 带 seq 与 changes，no_change 带空 seq）。任何
  后续 `publish_revision(name)`（同进程、重开后、合并/检查点/换版后）先读
  已发布标记并原样返回，不再判定、不再提交、不再投递。按稿名查询用
  `lib.revision_publication(name)`。
- **发布崩溃恢复**（复用主 WAL 作为发布是否生效的证据）：重开时
  `_recover_revisions(wal_records)` 在主 WAL 重放之后、WAL 截断之前运行：
  1. 清扫无 `draft.json` 的创建残留、原子写临时文件与过期稿内快照；
  2. 稿内索引不可打开时用 `analyzer.pkl + baseline.json` 重建，再把
     `edit.log` 全部记录折叠成最终状态幂等应用；撕裂日志尾先截断；
  3. 对 `publish.json` 中 phase=decided 的意图，用 `(稿名, token)` 在存活
     主 WAL 的 batch 记录中查找：找到 → 该发布的正式批次已在恢复历史中（宿主
     重放保证索引与镜像日志一致），于是把稿件确认为 published 并写入该 seq 与
     原 changes（等价于"未应答发布整体发生"）；找不到（WAL 记录被撕裂截断或
     尚未写入）→ 删除意图、稿件回到 editing，之后重新申请按恢复后的正式状态
     重新判定（等价于"整体未发生"）。phase=committed 的意图只需校正
     `draft.json` 标记。
  由此杜绝两种坏状态：稿件显示未发布而正式库已改（token 对账补登），或稿件
  显示已发布而正式结果缺失（published 标记只在正式提交全链路耐久后写入，恢复
  补登也以 WAL 批次为准并由宿主重放落地）。恢复后再次发布要么返回已对账的原
  seq（绝不重复交付同一批），要么走全新判定/新提交（不会覆盖恢复后其他人完成
  的正式修改——判定始终读取当前正式内容且与正式写共用同一把锁）。

## 语义保证（与需求逐条对应）

- 视图打开即固定一份完整已提交内容及其规则版本；已打开的视图保留原有命中
  与正文（`TestViewPinning`）。
- 换版生效前新视图用旧规则读新内容；生效后一律新规则且包含全部已确认修改
  （`TestSwitch`、`TestMS19Scenario`）。
- 视图命中集合 = 同版本规则全新普通 Whoosh 索引的命中集合
  （`TestFreshIndexEquivalence`，随机增删改 + 换版全程比对）。
- 换版耗时/停顿时写入者照常提交、新视图照常打开；旧视图不阻止换版生效；
  多写入者、多时点视图与段合并交错时合法读写不因换版失败
  （`TestSwitch`、`TestMerge`、`TestConcurrency`）。
- 崩溃后：已确认的文档变更与规则换版不回退；来不及应答的提交/换版恢复后
  可有完整效果也可无效果；残缺写入不可见；恢复出的版本、正文、单词与短语
  命中对应同一个完整状态；未确认的换版可重新发起（`TestRecovery`，子进程
  `os._exit` 模拟断电点，含 WAL 已写/索引未写、switch_commit 已写/meta 未写
  两个精确崩溃点）。
- 订阅初始清单确认前同名重连恒取原清单，且与中心继续提交、合并、检查点、换版
  交错也不变；确认后从该序号之后按提交顺序逐批取得变更，批次不拆、不漏、不合并，
  批内每编号只给最后正文或删除标记；换版、合并、空提交不产生批次
  （`TestInitialListing`、`TestChangeBatches`）。
- 镜像应用初始清单及随后各批后，在任一返回序号上的正文/删除结果都等于中心在该
  提交位置的内容（`test_apply_through_every_seq_matches_center_state`，随机
  增删改逐序号与读视图比对）。
- 两个订阅可在不同序号初始化，各自独立确认连续前缀；重开后从各自上次确认处继续，
  未确认批次重读序号与内容不变，重复确认不使进度倒退；一站暂停不阻塞另一站
  （`TestConfirmation`）。
- 崩溃后已确认的订阅进度保留，未应答操作整体生效或整体不生效，残缺批次不交付，
  可补收批次与恢复后的库处于同一提交历史
  （`TestSubscriptionRecovery`，子进程 `os._exit` 精确断电点）。
- 所有登记订阅都确认的历史在 `checkpoint` 时实际释放磁盘，落后站点需要的批次保留；
  两篇现行手册、初始清单已确认、交替 256 批各约 16 KiB 高熵正文，全部确认并合并、
  检查点、重开后，目录占用相对同样合并后的初始状态增加不超过 1 MiB，且镜像仍能
  订阅下一批变更（`test_disk_budget_after_256_large_batches`）。

### 编辑权分派（班组交接）

- `assign` 把一组已存在手册交给指定班组并返回凭据；含不存在编号时整次分派失败、
  原有分派全部继续有效；重复编号、空分派、非法班组名被拒（`TestDispatch`）。
- 再次分派同一编号签发新凭据，旧凭据对该编号立即失效，即使班组名称相同；上一班的
  迟到凭据提交因此明确失败而不是覆盖新正文（`test_redispatch_invalidates_old_credential_even_for_same_crew`、
  `examples/shift_handover_demo.py`）。
- 分派只改变编辑权：不消耗提交序号、不改变搜索内容、不产生镜像批次
  （`test_assign_does_not_change_content_or_mirror`）。
- 凭据提交整批全有或全无：任一编号当前不属于该凭据即整批拒绝，无序号被消耗、无部分
  写入；换班前后打开的搜索视图各自保留打开时的正文与命中，段合并不改变这些结果
  （`TestSubmission`、`TestMirrorAndViews`）。
- 已纳入分派的编号无法经 `add/update/delete/commit` 普通入口绕过编辑权；未纳入分派的
  编号照常使用普通操作（`test_ordinary_write_blocked_for_assigned_manual`、
  `test_unassigned_manuals_keep_ordinary_operations`）。
- 一次获准改稿即一次正式提交，镜像按原顺序收到一个不拆分的变更批次，分派本身不产生
  批次（`test_accepted_submission_is_one_mirror_batch_in_order`）。
- 请求编号幂等：重发同一（凭据, 请求编号）返回原结果且不再次写入，即使凭据已失效、
  索引段已合并、已做检查点或资料库已重开；同凭据同请求编号改投不同正文或编号集合抛
  `RequestConflictError`；请求编号按凭据隔离；从未成功的请求不被缓存、按当前编辑权
  重新判定（`TestIdempotency`）。
- 分派与改稿在多线程高竞争下被串行化为一条提交顺序，镜像所见提交序号连续唯一，绝不
  出现部分批次（`TestInterleaving`，8 线程 × 120 轮随机分派/提交压力）。
- 崩溃后已确认的分派与改稿保留，未应答操作整体生效或整体未生效；WAL 仅落盘而快照
  未及更新时，重开从 WAL 重建持有关系；恢复出的编辑权、搜索内容与镜像批次对应同一
  提交顺序；撕裂的日志尾被截断为"该操作未发生"（`TestDispatchRecovery`，子进程
  `os._exit` 精确断电点 + 手工撕裂 WAL）。
- 分派与分析器换版、段合并、检查点、重开全程兼容：换代后编辑权与幂等请求依旧成立
  （`TestDispatchWithVersionSwitch`）。

### 具名修订稿（校对整稿）

- 稿名库内唯一：重复创建抛 `RevisionAlreadyExistsError`；非法稿名（路径分隔符、
  NUL、`.`/`..`、空白）抛 `ValueError`；不存在的稿件查询/发布抛
  `RevisionNotFoundError`（`TestRevisionCreation`）。
- 创建即一个完整正式提交状态：`base_seq` 等于创建时 `lib.last_seq`，
  `baseline.json` 保存全部现行编号与正文，稿内未修改手册保持创建内容；稿内搜索
  恒用创建时分析器与规则版本标签——正式换版到连字符规则后，新建/已开的稿内视图
  仍按旧规则切词，且稿内命中集合等于用创建分析器对稿内最终内容全新建索引的命中
  集合（`TestDraftViews`、随机等价比对）。
- 稿内可分批 add/update/delete（批内同编号最后操作生效）与 `batch()` 上下文；
  两个稿件内容互不可见；稿内编辑不改变正式搜索结果、不消耗正式序号、不产生镜像
  批次（`TestDraftEditing`、随机 oracle 压力 `oracle` 场景）。
- 稿内视图是硬链接私有快照：后续稿内编辑、整稿发布、正式换版/合并、甚至关库重开
  后，已打开视图的命中与正文不变（`test_open_draft_view_pins_against_later_edits_and_publish`、
  `test_open_draft_view_survives_library_close_and_reopen_in_process`）。
- 关库重开后未发布稿件可继续编辑；正式段合并、`checkpoint`（含订阅水位回收与
  WAL 截断）、规则换版均不丢失稿件、edit 历史或原始参照（`TestRevisionPersistence`）。
- 发布三方判定逐条正确：`C==O` 采纳、`C==D` 免改、其余冲突；不存在的编号以
  `None` 参与（新建冲突、删除冲突均覆盖）；冲突一次性返回**全部**编号及各自
  original/draft/current，冲突时无任何正式写入与镜像批次，稿件仍可编辑，消解后
  可再次发布成功（`TestRevisionPublication`）。
- 无冲突时只把真正需要改动的编号（采纳集合）作为**一个**正式提交，保留其他人
  独立做出的正式修改；正式搜索按发布时规则命中；镜像只收到该提交的一批实际变化，
  批内每编号一次；`C==D` 的编号不进入提交；全部已一致或稿内无变化时发布为
  `no_change`，不新增文档提交、不产生镜像批次。
- 发布遵守编辑权：实际写入集合中任一编号当前被分派持有（普通入口不可改）时整稿
  抛 `EditOwnershipError`、无序号消耗、稿件仍 editing；若被锁定编号已由凭据提交
  达到稿内结果（`C==D`）则它不在实际写入集合中，不阻挡其余编号发布。
- 成功发布的稿件关闭编辑（再改抛 `RevisionClosedError`）；按稿名可查询原发布的
  提交序号或无变化结果；同稿重复申请、同进程或重开后重复申请均返回原结果，不新增
  提交、不重复交付镜像批次（`test_repeated_publish_returns_original_result_no_duplicate`）。
- 崩溃恢复：稿内编辑日志仅落盘/索引未写时重放重建；发布在"意图已写/WAL 未写"、
  "WAL+日志已写/索引与 meta 未写"、"正式提交全耐久/稿件标记未写"三个精确断电点
  （子进程 `os._exit`）下，重开后分别正确选择"未发生→重新申请成功且镜像一批"或
  "已发生→按 token 对账为原 seq 发布"，正式索引、镜像批次、稿件标记三者一致；
  已落地发布之后其他人的正式提交在崩溃后保留，重开再发布不覆盖它、不重复投递
  （`TestRevisionCrashRecovery`，`revision_crash_child.py`）；手工撕裂稿内
  日志尾与无 `draft.json` 的创建残留均被安全截断/清扫。

## 已知边界

- 单进程单开（进程内注册表 + flock 双重防止重复打开）；不支持多进程同时写。
- 视图快照为硬链接复制，打开视图 O(目录项数)；关闭视图即释放。
- 换版期间写入吞吐不受影响，切换临界区只排干尾部队列，通常很短。
- 每次提交都会 fsync WAL、变更日志与 meta，并 fsync 当前代目录（掉电级持久性；
  进程崩溃仅靠页缓存即可）。每次 `assign` 与每次凭据提交还会原子重写 `dispatch.json`。
- 分派只增不减：本层提供"移交"而无"撤销分派"，某编号一旦被分派，其编辑权只能随下一次
  `assign` 转给新凭据，不会回到无主的普通可写状态（如需要可显式分派给一个收口班组）。
- 变更日志按落后订阅的需求保留：任一登记订阅未确认的批次都不能回收，长期暂停的
  订阅会让日志持续增长；用 `drop_subscription` 注销不再需要的站点后即可释放。
- 初始清单是完整正文快照，库很大时新建订阅的首次清单为 O(现行文档总大小)。
- 成功请求的幂等登记随 `dispatch.json` 长期保留（检查点不回收它，以保证任意迟到重发
  都能返回原结果）；请求编号空间很大但仍由调用方保证在凭据内唯一、稳定。
- 修订稿是校对工作区而非第二套正式历史：稿内编辑不受编辑权分派限制（校对可改任何
  稿内副本），但整稿发布的实际写入集合仍受分派守卫约束——一旦某编号被分派且未由
  持有凭据先行改成稿内结果，该稿发布必然被 `EditOwnershipError` 整稿拒绝；这类
  编号应走凭据提交渠道落地。
- 修订稿及其 `baseline.json`、`analyzer.pkl`、`index/`、`edit.log` 长期保留在
  `drafts/<name>/` 下（发布后也保留，以支撑按稿名查询原发布结果与崩溃对账）；
  稿内编辑日志不做压缩，长期高频稿内编辑会增长，可用 `lib.drop_revision(name)`
  删除不再需要的稿件。稿件不参与订阅水位回收与检查点，也不受正式换版删代影响。
