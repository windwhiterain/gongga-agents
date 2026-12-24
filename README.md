# gongga-agents

社区共建的「机器无关」内容仓库：一份 provider 目录、一份 language server 目录，以及独立的 LSP daemon。
gongga 启动时把它 clone 到 `~/.agents/gongga-agents/`，以后按层读。

## 布局

与 `~/.agents/` 同构，所以同一条相对路径在两处含义相同：

```
gongga-agents/
  providers.toml   # provider 目录：端点、模型、上下文、模态、思考等级、价格、额度查询
  providers/       # 额度查询脚本（quota_query.script 引用）与分时价格计算（price.py）
  language-servers.toml # 语言 → 候选 language server（按顺序）→ 启动命令
  gongga_lsp/      # 独立 LSP daemon、客户端、CLI 与 IDE stdio proxy
  gongga_device/   # 资源无关的独立设备 daemon、租约、客户端与 CLI
  skills/          # model_pool、lsp 等技能（`~/.agents/skills/*` 指向这里）
  scripts/         # publish.sh：把主检出里还没提交的改动做成一次公开提交
  pyproject.toml   # 安装 gongga_lsp / gongga_device 与对应 CLI 命令
```

## Standalone LSP daemon

The `gongga_lsp` Python package owns one detached language-server process per
canonical project root and language. Gongga, other harnesses, and IDEs attach to
the same daemon, so they share open documents, document versions, requests, and
the latest diagnostics. The daemon is independent of Gongga server restarts and
session or channel cancellation.

`gongga-lsp create` and `gongga-lsp close` are lifecycle signals: they return after
spawning or signalling the daemon, without waiting for language-server
initialization or process exit. Use the explicit client-side waits when needed:

```text
gongga-lsp create --project <root> --language rust
gongga-lsp wait-ready --project <root> --language rust
gongga-lsp request --project <root> --language rust textDocument/definition <params-json>
gongga-lsp rename --project <root> --language rust --path src/lib.rs --line 12 --at symbol --new-name replacement
gongga-lsp close --project <root> --language rust
gongga-lsp wait-closed --project <root> --language rust
gongga-lsp proxy --project <root> --language rust
```

`request` synchronizes every local `file://` URI found in its parameters from disk
before sending the request. `rename` accepts exactly one of `--at <unique-symbol>`
or `--column <1-based-column>`; `--path` is resolved against `--cwd`, and `--uri`
is an alternative. It reads and validates every WorkspaceEdit target before
changing any file and reports the changed file URIs.

The community `language-servers.toml` remains the single public server registry.
`GONGGA_AGENTS_DIR` selects another community checkout. Daemon records live under
`%LOCALAPPDATA%/gongga/lsp` on Windows and
`$XDG_CACHE_HOME/gongga/lsp` (or `~/.cache/gongga/lsp`) on Unix; each record is keyed
by the canonical project root and language and includes a loopback endpoint and
per-daemon token.

Known shutdown limitation (tracked separately, not fixed here): `gongga_lsp/daemon.py`
still has the pre-fix shutdown pattern that `gongga_device/daemon.py` already replaced.
Its `finally` block awaits `listener.wait_closed()` and client handlers await
`writer.wait_closed()`; on Windows proactor loops (Python 3.12.1+) these can wait for
the client peer to close while shutdown holds up teardown. The follow-up should adopt
abort-based teardown (cancel handler tasks, abort transports, close the listener
without awaiting peer close) before calling `server.stop`.

## Standalone device daemon

The `gongga_device` Python package is the resource-agnostic counterpart of
`gongga_lsp` for machine-level devices (a desktop, a browser). One detached
daemon per device identity owns the native connection through a `ResourceAdapter`,
multiplexes any harness's clients over token-checked loopback JSON-lines, serves
retained state to late-attaching clients, and broadcasts subscribed events. A
daemon has no idle timeout and survives harness, session, and channel restarts.

The daemon issues the cross-harness write lease (`lease.py`): one client at a
time may run adapter methods where `requires_lease` is true, readers run freely,
and a refused acquisition returns the current holder fact. A lease is bound to
its owner connection and is released on explicit release or holder disconnect.

Adapters implement `ResourceAdapter` (`adapter.py`) and are named by an explicit
`module:attribute` path (or a builtin name such as `counter`); there is no silent
fallback adapter. Records live outside any checkout in
`%LOCALAPPDATA%/gongga/devices/<sha256-of-device>/` on Windows and
`$XDG_CACHE_HOME/gongga/devices` (or `~/.cache/gongga/devices`) on Unix;
`GONGGA_DEVICE_REGISTRY_DIR` overrides that root.

```text
gongga-device create --device <id> --adapter <module:attribute> [--wait-ready]
gongga-device wait-ready --device <id>
gongga-device attach --device <id>
gongga-device lease --device <id> acquire|release [--metadata JSON] [--token T]
gongga-device request --device <id> <method> [params-json] [--lease-token T]
gongga-device subscribe --device <id> [event ...]
gongga-device close --device <id> [--wait-closed] [--force]
gongga-device wait-closed --device <id>
```

Other harnesses can import `gongga_device.SyncDeviceClient` or
`gongga_device.AsyncDeviceClient` instead of invoking the CLI.

### 技能是 Python 包

`skills/<name>/` 只要有 `__init__.py` 就是一个技能：**公开函数就是它的 API**，
调用一律走 `run_skill(id="<name>", cmd={"name": "<函数>", "args": {...}})`，没有第二条命令行入口。

- 参数就是函数的参数：JSON 的键名与形参同名，默认值写在签名里。**值原样交给函数**：对象还是对象、
  列表还是列表、`true` 还是 `bool`；注解不转换任何值，它只是说明。少一个必填参数是 Python 自己的
  `TypeError`，多一个不存在的名字在这里就被拒绝。
- 实现可以留在旁边的脚本里（`clean-disk.ps1`、`browse.py`），包只负责给动作命名与传参——那个脚本
  有自己的命令行，函数把它**当程序**起，不把调用拼成一句话再解析回来。Python 的实现（`pool.py`、
  `latency.py`…）没有这层：包按名字调用它的函数。不再有 `metadata.entry`。
- `SKILL.md` 写清每个函数的名字、参数与返回值；它是读者的唯一说明，不再转述一条命令行。

`quota_query.script` 里的路径**相对 `providers.toml` 自己所在的目录** —— 社区条目的
`providers/deepseek.py` 指向这个仓库里的脚本，私有条目的同名路径指向
`~/.agents/providers/deepseek.py`。

## gongga 怎么找

一个 roster 文件：`~/.agents/gongga-agents/providers.toml`。服务端只读它。

- **目录不存在就 clone**：启动时异步 clone 一次；之后启动时和每小时各异步 `fetch` + 快进一次。
  断网只 warn，用本地已有副本继续，不影响 gongga 启动。
- **不再有第二层**：以前还有一份 `~/.agents/providers.toml` 作为私有覆盖、每次读按字段合并。
  那条路删掉了 —— 两份文件无法回答"现在这个价是哪个价"，而且本机的东西没有自己的历史。
- **一个分支**：这个 clone 的**检出永远是 `main`**（服务端读的是它的工作区）；上游更新是快进。
  密钥不在仓库里，见下面的「密钥政策」。
- **脚本查找**：`quota_query.script` 是相对该文件的路径，所以只在自己的 clone 里找。
- 显式指定单文件（`GONGGA_PROVIDERS_CATALOG=/path/to/providers.toml`）时只用那一个。

## 三种表：模型事实、接入面、供给

同一个模型可以有好几条路走到：按量、套餐、中转站。旧写法把模型挂在路线下面，于是
`ernie-5.5-flash-preview` 在千帆的按量面和套餐面上各抄了一份 13 行事实 —— 两份靠人记着同步，
而真正不一样的只有价格和线上名字。

所以现在可以写成三张表，gongga 读的时候再折成同一个形状（`crates/server/src/providers/layers.rs`）：

- `[[model]]` —— 模型是什么，只写一次：上下文、最大输出、思考档位、模态、参数量。
- `[[route]]` —— 怎么到得了：端点、`key_env`、缓存、额度查询。它就是原来的 `[[provider]]`。
- `[[serving]]` —— 某条 route 卖某个模型：`route` + `model`，可选 `wire_id`（这条面在线上
  用的名字，缺省就是模型 id），以及任何"这条面不一样"的字段，主要是 `price` ——
  分时段价格写在 `[[serving.price.band]]`，规则与旧的 `[[provider.model.price.band]]` 相同。

```toml
[[model]]
id = "ernie-5.5-flash-preview"
context = 1000000
max_output = 1000000

[[route]]
id = "qianfan-token-plan"
key_env = "QIANFAN_TOKEN_PLAN_API_KEY"
  [[route.endpoint]]
  id = "openai"
  api = "openai-completions"
  base_url = "https://qianfan.baidubce.com/v2/tokenplan/personal"

[[serving]]
route = "qianfan-token-plan"
model = "ernie-5.5-flash-preview"
```

三条要记住的：

- `[[provider]]` 原样有效：它是"这条 route 只卖一个模型"时的内联写法，两种写法可以共存
  （本文件已经全部迁到三层，新加的条目请照着三层写）。
- **顺序就是默认**：服务端的默认模型取列表第一行，而折出来的顺序就是**文件里出现的顺序**
  —— 所以挪动块会挪动默认模型。全部是三层之后，`[[route]]` 的位置决定它的位置。
- 三层写法要新的 gongga 才看得见：旧二进制忽略 `[[model]]` / `[[route]]` / `[[serving]]`，
  那些 route 在它眼里不存在 —— 迁移要跟着二进制走。

## 中转站：只写"这条 route 也卖它"

中转站的模型清单是 `/models` 在运行时给的（`models_script`），但**事实不必跟着抄一遍**。
只要那个模型在别处已经是一条 `[[model]]`，这里就只写供给：

```toml
[[serving]]
route = "opencode-go"
model = "qwen3.8-max"
```

价格、标题这些"只有这条 route 知道"的字段由脚本补进来：脚本返回的行与静态行同 id 时，
`Model::fill_gaps_from` 只填空缺的字段，文件写过的（上下文、上限、思考档位）一律保留。
所以中转站调价不用改这份文件，写死的事实也不会被它覆盖。脚本里没人声明过的模型仍然整行
出现，行为与以前一样。


## 密钥政策

**密钥不进任何 git 仓库** —— `main` 也不写。服务端只从两个地方读，
**keystore 优先**：

1. `~/.agents/keys.toml` —— 一个 `[keys]` 表，provider id 到 key。`~/.agents` 不是仓库，
   所以这个文件永远不会被提交：

   ```toml
   [keys]
   deepseek-official = "sk-..."
   kimi-coding = "sk-..."
   ```

   改一行、保存即热更新：服务端把该文件和 roster 一起按 mtime 判断是否重读，下一次请求
   就用新 key，不用重启。
2. 环境变量，名字由 roster 里的 `key_env` 指明 —— 适合一次性的
   `DEEPSEEK_API_KEY=... gongga-cli ...`，或者还没写 keystore 的机器。

   ```bash
   setx DEEPSEEK_API_KEY "sk-..."   # Windows：写进用户环境变量
   export DEEPSEEK_API_KEY=sk-...   # macOS / Linux
   ```

顺序不能反：**keystore 赢过环境变量**。`setx` 写的是注册表，而 Windows 上进程的环境块只在
创建时从父进程拷贝一次。从 2026-10-26 就开着的 VS Code / pwsh 里启动 gongga，继承到的是写键
之前的旧环境；若环境变量优先，一次热更新就会被陈旧进程永久遮蔽，轮换密钥只能靠重启。文件是
服务端每次解析前都会重新看的东西，所以它说了算。

roster 里的 `key = "..."` 会被**忽略**：roster 是 git 检出，写进去的密钥就是 git 里的密钥，
留这条路径开着等于邀请那次泄露再来一次。

## 怎么贡献

1. 改 `providers.toml`：新字段能用就带上 `source` 与 `retrieved`（查证来源与日期）；官方没写的标 `unverified`。
   规模写进 `[provider.model.params]`：`total` / `active`（单位十亿参数），MOE 的激活参数按 token 计；
   厂商没公布就整块不写，别猜一个数。
2. 每个模型必须有 `tier`：`flash` / `pro` / `sota` / `test`。它是**人对这个模型值不值得
   派活的判断**（不是算出来的），`model_pool` 只读不猜；改档就是改这一行，不用重新编译。
   哪个模型被鼓励用（倍率、白名单）在 `skills/model_pool/preference.toml`。
3. 新的额度查询脚本放 `providers/`，并在对应 provider 的 `quota_query.script` 里用相对路径引用；
   `providers/probe.py` 可以离线跑全部解析器。
4. 价格分时段就写 `[[provider.model.price.band]]`（三层写法是 `[[serving.price.band]]`）：
   `days` 只能用 `workday` / `weekend` / `holiday` / `rest_day` / `makeup_workday` 这五个词（定义在 `providers.toml` 顶部），
   `hours` 写固定时段，价格写这个时段的数。**最宽的那个档放最后且不写 `days`**，它就是其余全部；
   写反了会让工作日夜间按高峰价计费。想知道某时刻实际多少钱：`python providers/price.py`。
5. 缓存写在两处：**保留时间**是接入面级的事实（`cache_ttl` / `cache_ttl_note` /
   `cache_ttl_source`，写在 `[[provider]]` 或 `[[route]]` 下），**价格**照旧在供给上
   （`[serving.price]`，或旧的 `[provider.model.price]`）
   （`cache_read` / `cache_write` / `cache_write_5m` / `cache_storage`，按小时计的另配
   `cache_storage_unit`）。字段释义在 `providers.toml` 顶部。
   **保留时间要填两层，两层都要有数字**：`cache_ttl` 官方给了就用官方口径，没公布就写自己的
   估计并在括号里标「估」—— 留 `unverified` 等于这一行没有信息；
   `cache_ttl_estimate` 放拿来规划用的那个数，宁可是猜的也要有，**并标出处**：
   `cache_ttl_estimate_basis` 用 `community`（第三方实测/横评）/ `inferred`（按官方机制推）/
   `guess`（纯猜），`cache_ttl_estimate_source` 写 URL，纯猜的写"来源是猜的"和猜法。
   价格**不是可选的**：每一条 `[[serving]]` 必须有 `[serving.price]`，且 `input` / `output` /
  `cache_read` 三个数齐全、都 **> 0**——缺一个或写 0，`python scripts/check_prices.py` 就 exit 1，
  pre-commit 与 `scripts/publish.sh` 都过不了，服务端也会拒绝这个模型（没有 fallback，它不猜）。
  价格是广义的：没有免费模型，只有不收钱但仍然花时间、占着机器的模型。本地 / 自建的按时间记
  （`currency = "s"`，这张卡的秒数 / 每百万 token），官方限时免费的按它公布的恢复收费价记，
  缓存价没公布就按输入价的一成记；**在 `note` 里注明原始数据和换算标准**，标准全文写在
  providers.toml 的「缓存：保留时间与存储费」一节末尾。单位与币种由 roster 自己定
  （服务端不换算也不假设，只在同一个模型内部求和）；按套餐计费的照官方换算写同一组数；
  官方没给价的，写进 `note` 标明来源与口径，但**数值仍要填**，不要留空。
   **第三层是数字**：`cache_ttl_secs` 是那个估计的秒数，`cache_ttl_tier` 说它是哪一档
   （= 请求不指定缓存时长时落的那一档），`cache_ttl_tiers` 只在"另一档能明确要到且长度不同"
   时才写。厂商常常卖多档（Kimi 5m/1h、火山方舟隐式 + 显式 1h–7d、百炼隐式 + 显式 5m），
   而 gongga 今天不发任何缓存指令，所以规划只许用在役那一档；另外"命中是否续期"也是档与档的
   差别（Kimi/百炼续期，火山显式 expire_at 不续），写在 `cache_ttl_note` 里。
6. 法定节假日日期写在 `providers/statutory.toml`（国务院每年一次通知），由 `price.py` 读；
   放假调休表从 chinese-days 按年缓存到 `~/.agents/cache/`，不在仓库里。
7. 提交前确认：`grep -nE '"(sk|ak|flm_ak|user)_' providers.toml` 无输出。

## 提交往哪去：都进 `main`

`main` 是唯一的分支。一条判据仍成立：**换一台机器还成立吗？** 成立就是公共的，进 `main`；
不成立（内网 host、本机脚本、本机端口）就不该提交 —— 那是这台机器自己的事，不是仓库的内容。

不变量：**主检出始终检出 `main`**。服务端读的是**主检出的工作区**，不是分支名：roster 就是
`~/.agents/gongga-agents/providers.toml` 这个路径上的那个文件，机器侧 skill 是
`~/.agents/skills/*` 指向 `gongga-agents/skills/` 的软链。所以主检出一旦切到别的分支、
detach 到某个中间提交、或者停在 rebase 的冲突态，这台机器当场就在用别的内容跑，而且没有任何报错。

### 改、提交、推

```bash
cd ~/.agents/gongga-agents
git fetch origin && git pull --ff-only     # 先对齐上游（只快进）
# 改
git commit -am "providers: ..."
git push origin main
```

公共提交用区域前缀（`providers:` / `model_pool:` / `README:`）。`git push` 被拒
（`non-fast-forward`）只有一个原因：你开工之后上游又动了 —— `git fetch origin && git rebase origin/main`
再推一次。

服务端启动时和每次 `update_agents`：`fetch origin` → 快进 `main`。`main` 只快进，**不要合并**
`main` 和 `origin/main`；也不要 `push --force` / `--all` / `--mirror`。

### 主检出里改了还没提交？一条命令

把「哪些算公共的」交给 `--path`，剩下的原样留在工作区：

```bash
bash scripts/publish.sh -m "model_pool: weights" --dry-run          # 只说要做什么
bash scripts/publish.sh -m "model_pool: weights"                    # 所有改动都发出去
bash scripts/publish.sh -m "providers: glm" --path providers.toml   # 只发这一个
```

（一律用 `bash` 起头：有的 clone 不记录执行位（`core.fileMode=false`，Windows 上的 git
默认如此），文件在仓库里存成 `100644`，`./scripts/publish.sh` 在那种 clone 上会被拒绝执行。）

脚本在当前分支（`main`）上提交 `--path` 指名的路径、推给 `origin`。它留在身后的只有
`.git/publish/` 里的几份 diff（最近 10 份，`KEEP_PATCHES` 可改），那个目录在 `.git` 里，
任何提交都碰不到它，工作区里不会多出文件。`.gitignore` 也把脚本跑起来会掉在工作区里的东西
挡住了（`__pycache__/`、`.ruff_cache/`、`*.orig`、`*.rej`），所以 `git status` 里看到的只有
你自己的改动。

几条约定是脚本替你守的：只有 `--path` 指名的路径进提交，路径集合对不上就不推；改动落在
`providers.toml` 时还要过一遍密钥自查。

### 校验

```bash
git -C ~/.agents/gongga-agents branch --show-current         # 永远是 main
git -C ~/.agents/gongga-agents rev-parse main origin/main    # 推过之后两个 sha 相同
git -C ~/.agents/gongga-agents status --short                # 干净
```

#### 想验一个会推东西的东西：给它一个假远端，别给真的

**判据：一次验证里，「推」这个动作只允许推到一个能随手删掉的地方。**

这里踩过一次，代价很具体：想证明 `publish.sh` 在「别人的 clone」里也能用，就在本机 clone 了一份，
结果那个 clone 的 `origin` 指回本仓库的 `.git` —— 它推的 `main` 就是**真的** `main`。
于是本地 `main` 领先了 `origin/main`，正是上面说「不允许」的那个状态。抢救只有一条：

```bash
git -C ~/.agents/gongga-agents branch -f main origin/main   # 拨回来
```

那条探针提交没上 GitHub，只留在本地 reflog 里；但**它本来可能上去**。同样的三分钟，用假远端不会
留下任何要收拾的东西：

```bash
scratch=.dev/scratch                        # 仓库里建，别用 /tmp，用完删掉
rm -rf "$scratch"; mkdir -p "$scratch"
git init -q --bare "$scratch/origin.git"
git -C "$scratch/origin.git" symbolic-ref HEAD refs/heads/main
git clone -q "$scratch/origin.git" "$scratch/repo"     # 裸的，什么都没有

# 把要验的东西放进去，然后**在 clone 里**指一个假 upstream 再推：
git -C "$scratch/repo" remote add probe "$scratch/origin.git"
```

`scripts/publish.sh` 的 `--remote` 就是为这件事留的（`GONGGA_PUBLISH_REMOTE` 也可）：

```bash
bash scripts/publish.sh -m "scripts: probe" --path scripts/publish.sh --remote probe
```

三条不变量，任何一次「会推」的验证都该断言它们，而不是断言「脚本没说错话」：

1. 演练之后的 `origin/main` 与开始时**相同**（真远端没被碰过）；
2. 主检出的 `branch --show-current` 还是 `main`，`git status --short` 干净；
3. 本地 `main` 没有落后也没有领先：`git rev-parse main origin/main` 两个 sha 相等。
