# Encore · 实验三开发环境

从 VS Code 的“文件 → 打开文件夹”选择 Encore，确认左下角分支为 lab3。终端应处于包含 requirements-dev.txt 的目录。

## 一键验收

在 Encore 根目录运行 ` .\.venv\Scripts\python.exe -m scripts.verify `。首次安装或更新开发依赖时执行下方的 requirements-dev.txt 安装命令。测试自行创建临时数据库，无需启动 Demo 或切换账号。

脚本依次检查编译、格式、静态规则和圈复杂度，再运行所有测试。任一检查失败时返回非零退出码。打开 htmlcov/index.html，点击模块名查看未执行的行和分支。覆盖率仅反映本次运行触及的代码，不能说明结果一定正确。

## 实验三业务服务

首次体验用开发依赖运行练习服务。每次启动重建一份临时数据，密码打印到本机终端。打开 http://127.0.0.1:8081/ 查看练习步骤，Ctrl+C 退出。

```powershell
.\.venv\Scripts\python.exe -m encore.demo
```

正式服务也使用 8081，请先关闭练习服务。首次使用时逐条创建受信角色，密码为 8 至 128 个字符。再次运行只需最后一行。数据保存在 data/encore.db。

```powershell
.\.venv\Scripts\python.exe -m scripts.account organizer organizer
.\.venv\Scripts\python.exe -m scripts.account admin admin
.\.venv\Scripts\python.exe -m scripts.account checker checker
.\.venv\Scripts\python.exe -m encore.main
```

打开 http://127.0.0.1:8081/docs 。观众先调用 POST /register。所有角色用 POST /login 登录，复制 token 值到 Authorize。时间采用 Unix 秒，价格采用分。

1. 主办方创建 events、添加 shows 和 tiers、submit。管理员 review 时选择 approve。主办方将检票员编号绑定到场次。
2. 观众建立 attendees 和 plans。tiers 按优先顺序填写。buy 的 key 由调用方指定，同一请求重试时不变。售罄可用 wait 同时登记所选档。队首人数不足以整组分配时等待。
3. 普通订单锁定 300 秒。候补 offer 暂留 300 秒，confirm 后另计支付时间。所有付款截止时间均不晚于开演。检票窗口暂定出票后至演出结束。开演前未核销票暂按原价退款。取消演出后未用票作废，退款待办见 refunds-due，由购票人逐张退款。
4. 付款、退款、短信均为本地模拟。日历导出 /my/calendar.ics 是快照，导入后调整或取消须自行同步。社区投稿统一进入人工审核，管理员批准后才公开，图片或视频以原始 JPEG 或 MP4 请求体上传，最大 16 MiB。
5. 在项目目录运行 ` .\.venv\Scripts\python.exe -m pytest -q `。测试使用临时库。实验五公共评测契约另行实现。

## 已配置的电脑

本机的 .venv 由上一级 runtime312 中的 Python 3.12 创建。请将这两个目录保留在现有位置。虚拟环境只供本机使用，不放入 Git 或提交包。

在 VS Code 的 PowerShell 终端中，执行以下命令。直接指定解释器即可运行，无需修改系统执行策略或全局 PATH。

```powershell
.\.venv\Scripts\python.exe -V
.\.venv\Scripts\python.exe -m pip check
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m scripts.check_env
```

最后一条会启动 Uvicorn，此时终端保持运行。浏览器打开 http://127.0.0.1:8080/docs，在 POST /probe 下点 Try it out，填写 {"value":48000} 并执行。预期返回 201 和价格 48000，表示 480 元。将数字改成 -1 应得到 422。再打开 http://127.0.0.1:8080/health，若只成功写入一次，rows 应为 1。回到终端按 Ctrl+C 关闭服务。

通过 Ctrl+Shift+P → Tasks: Run Task 也可启动本机的 Encore 自检任务。若 VS Code 提示选择 Python 解释器，使用 Python: Select Interpreter 并选择 .venv 下的 python.exe。

## 新电脑重建

安装 64 位 Python 3.12 后，在项目根目录执行以下命令。第一行适用于装有 Windows Python Launcher 的机器。

```powershell
py -3.12 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -r requirements-dev.txt
```

requirements.txt 保存运行依赖，requirements-dev.txt 另含测试、覆盖率、HTTP 客户端和静态检查工具。两个 .in 文件记录直接选用的依赖范围。Windows 虚拟环境不能作为实验五 Linux 镜像的离线依赖。

## 数据怎么走

浏览器把 JSON 交给 FastAPI，Pydantic 先检查整数类型和 0 至 1000000 分的范围。通过后，sqlite3 写入临时表 probe，提交事务后重新连接并读取这条记录。服务正常退出时临时目录会清理。该表仅用于环境验证。

业务库与临时自检隔离。自检使用 8080，业务使用 8081。

