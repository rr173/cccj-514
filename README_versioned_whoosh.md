# versioned_whoosh — 可换版的 Whoosh 维修资料库

把一个已有的 Whoosh 磁盘索引接入一个**可换规则版本**的资料库。资料库对正文
字段的搜索规则（分析器）可以在线切换：切换后，存量手册与新增手册按**同一种
含义**被搜到——不会再出现"同一索引里一半文档按旧规则切词、一半按新规则切词"
的混合状态（即题目中 `MS-19` 被拆开、短语 `"MS-19 meter"` 只能命中新文档的
问题）。

## 目录

- `versioned_whoosh/` — 库本体（`Library` 是唯一逻辑入口；`dispatch.py` 为编辑权分派层）
- `versioned_whoosh_tests/` — 测试套件（unittest，含子进程崩溃恢复测试；`test_dispatch.py` 覆盖班组交接）
- `examples/ms19_demo.py` — 重现题目 MS-19 场景的演示
- `examples/mirror_subscription_demo.py` — 镜像订阅演示
- `examples/shift_handover_demo.py` — 班组交接、迟到改稿明确失败的端到端演示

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

# 维护
lib.merge()        # 合并当前代索引段（optimize）
lib.checkpoint()   # 回收所有登记订阅都已确认的历史，再截断 WAL
lib.close()        # 关库；已打开的视图不受影响；订阅进度已落盘，重开可续
```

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
