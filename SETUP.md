# Encore · 实验三开发环境

从 VS Code 的“文件 → 打开文件夹”选择 Encore，确认左下角分支为 lab3。终端应处于包含 requirements-dev.txt 的目录。当前阶段只验证框架与数据库的连接。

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

正式开发时再建立持久化库，先建用户、场馆、演出、场次和票档，随后实现订单、明细、付款、电子票和候补记录。业务库与临时自检隔离。实验五的 /v1/ready 和 /v1/item 需要按课程契约另行实现。

