---
name: daily-signin
description: 给这台机器上已登录的三个 AI 桌面端每天自动领免费积分——Trae CN、MiniMax Code、WorkBuddy。读各客户端自己写出的登录态（不复制、不打印密钥），幂等领取，并把一个每天 09:00 起随机窗口内触发的 Windows 计划任务挂上去。任何"自动签到 / 领积分 / 今天签没签 / 定时任务装在哪 / 为什么不签了"的问题用它。
compatibility: Windows（计划任务用 schtasks 与任务 XML）；纯 Python 标准库，无需 pip。凭据来自本机已登录的 Trae CN（%APPDATA%\Trae CN）、MiniMax Code（~/.minimax/auth）；WorkBuddy 不用凭据文件，走客户端自己的本地管道（客户端需装好并登录过，没在跑时本 skill 会先启动它）。
---

# 每天自动领积分

三个客户端每天各有一份免费积分，手动签容易忘。这个包直接调它们的签到接口：
不模拟点击、不要求用户手工导出任何密钥；WorkBuddy 那端由客户端**代发**请求，
所以它需要客户端在场（没在跑就先启动）。

```python
run_skill(id="daily-signin", cmd={"name": "doctor", "args": {}})
run_skill(id="daily-signin", cmd={"name": "status", "args": {}})
run_skill(id="daily-signin", cmd={"name": "claim", "args": {}})
run_skill(id="daily-signin", cmd={"name": "install_task", "args": {}})
run_skill(id="daily-signin", cmd={"name": "ls_task", "args": {}})
run_skill(id="daily-signin", cmd={"name": "remove_task", "args": {}})
```

| 函数 | 参数 | 作用 |
|---|---|---|
| `doctor` | 无 | 三端凭据能不能读、读不到的原因、计划任务在不在 |
| `status` | `platform="all"` | 只读：今天签没签、连签第几天、积分 |
| `claim` | `platform="all"` | 幂等领取：先查状态，未签才领；WorkBuddy 没在跑会先启动客户端；写一行日志 |
| `install_task` | `at="09:00"`, `random_minutes=45` | 挂每日计划任务，起点在 `at` 之后的随机窗口内 |
| `ls_task` | 无 | 任务在不在、下一次什么时候跑、上次结果 |
| `remove_task` | 无 | 删掉任务 |

`platform` 取 `all`、`trae`、`minimax`、`workbuddy`，或逗号分隔的多个。

## 三端怎么拿到底气

| 平台 | 凭据 / 通道 | 接口 |
|---|---|---|
| Trae CN | `%APPDATA%\Trae CN\User\globalStorage\storage.json` 的 `iCubeAuthInfo://icube.cloudide`（AES-128-CBC，密钥由 SHA-512 派生）；设备号取自 `ahanet\tt_net_config.config` | `api.trae.cn/trae/api/v2/ug/checkin_credits/{status,claim}` |
| MiniMax Code | `~/.minimax/auth/<env>/<region>/mcode-public/auth.json`（`mmoat_` / `mmort_`） | `agent.minimax.cn/minimax-cloud/api/v1/signin/{status,claim}` |
| WorkBuddy | 客户端自己的本地管道 `~/.workbuddy/wbipc/endpoint.json`（管道名 + 票据），请求由客户端代发 | `POST /v2/billing/meter/{checkin-activity-status,daily-checkin}`，经 `c:wb.request/http.fetch` |

三个接口都是社区逆向的协议，不是官方 API：客户端升级可能改协议、改加密。协议来源与
每一处逆向的实测日期写在 `references/protocols.md`，失效时从那里接着查。

## 三处必须照客户端做的细节

- **Trae 的 `x-device-id` 只能是 aha 注册的纯数字 id。** 发 UUID 形态的 id 时 `status` 照常
  返回（看起来"正常"），而 `claim` 恒回 `9074`——它读起来像限流，其实是设备号不被认可。
- **MiniMax 的 refresh token 是轮换制。** 换发后旧 token 立刻作废，所以刷新必须把新的
  `accessToken`/`refreshToken` 原子写回 `auth.json`，并让同目录 `auth-state.json` 的
  `generation` 与凭据里的相等。只调刷新不写回，等于把用户的客户端登出。
- **WorkBuddy 的签到接口要 `X-Device-Token`**（Turing 设备令牌，由客户端原生
  `TuringShieldSDK` 用本机指纹算），磁盘上的凭据造不出来——直接 curl 会被网关用 HTML 401
  挡掉，看起来像凭据过期，其实请求根本没到业务层。所以这一端让客户端代发：管道是 NDJSON
  帧，握手 `session_hello` → `session_challenge` → `session_prove`（HMAC-SHA256，transcript
  每段前 4 字节大端长度），之后 `broker/GetPipe` 拿 `c:wb.request`，`http.fetch` 只接受
  相对路径（管道锁死在产品自己的域内）。

## 读不出来的时候

`doctor` 会说清是哪一端的哪一步：

- **Trae**：`storage.json` 不存在或没有 `iCubeAuthInfo` → 打开 Trae CN 登录一次。
- **MiniMax**：没有 `auth.json` → 打开 MiniMax Code 登录一次；`NO_SESSION` → 同样。
- **WorkBuddy**：客户端的位置按**卸载记录**查，不猜目录——它装在这里的
  `C:\SoftWare\WorkBuddy`，不在 `Program Files`。没装 → `doctor` 直接说；装了但没在跑 →
  `claim` 先启动它并在 `DIAL_SECONDS` 内反复拨管道；拨不通就如实报 `NO_AUTH`，
  而不是假装签过。

## 计划任务

`install_task` 写一份任务定义（XML）交给 `schtasks /create /xml`：每天 `at` 触发，
`<RandomDelay>PT{random_minutes}M</RandomDelay>` 让每次激活的启动时刻在窗口内重新抽一次，
并且不写 `<Principals>`——任务以注册它的账户运行、只在该账户已登录时运行、不存任何密码。
每次运行追加一行到 `~/.agents/signin-log.jsonl`（`~/.agents` 不是仓库）。

任务执行 `uv run --no-project python <runner>`；安装时把 `uv` 的绝对路径写进任务定义，
不依赖 PATH 上的 `python` / `python3`，也不指向会被替换的 harness venv。

判据是 `ls_task` 的两行：`random delay PT45M` 与不断变化的 `next run`。任务本身是否被
调度器按时拉起，取决于机器是否在开机、该账户是否已登录——这只能事后从
`Last Run Time` 与日志看，不能从注册成功推出来。

## 退出码

`claim`/`status` 的 `verdict`：三端都给 `CLAIMED`/`ALREADY`/`PENDING`/`INACTIVE` 时是 0；
出现 `NO_AUTH`/`NO_SESSION`/`NETWORK`/`ERROR` 时是 1——"没查清"不该看起来像"没事"。
`NO_AUTH` 与 `NO_SESSION` 的区别是前者没有凭据、后者凭据被拒，处置都是打开对应客户端。
