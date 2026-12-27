"""llama-server 的健康检查与拉起。

两个坑(本机实测):
- llama-server 是"被 job object 连带杀掉"的高发户: 跑得好好的、日志末尾没有报错、
  然后无声消失。所以拉起时必须脱离父进程的 job:
  优先用 CREATE_BREAKAWAY_FROM_JOB, 不行再退回 WMI(Invoke-CimMethod)。
- WMI 起的进程工作目录不是当前目录, 重定向路径必须写绝对路径。
"""
import os
import socket
import subprocess
import time
import urllib.error
import urllib.request

# Windows 创建标志
CREATE_NEW_PROCESS_GROUP = 0x00000200
DETACHED_PROCESS = 0x00000008
CREATE_BREAKAWAY_FROM_JOB = 0x01000000


def health(url, timeout=3.0):
    """检查 llama-server 的 /health. 返回 (ok, 详情)."""
    base = url.rstrip("/")
    try:
        with urllib.request.urlopen(base + "/health", timeout=timeout) as r:
            return (r.status == 200), f"HTTP {r.status}"
    except urllib.error.HTTPError as e:
        return False, f"HTTP {e.code}"
    except Exception as e:
        return False, str(e)


def port_busy(host, port, timeout=1.0):
    s = socket.socket()
    s.settimeout(timeout)
    try:
        s.connect((host, int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def start_llama(cfg, timeout=90.0):
    """按配置拉起 llama-server. 返回 (ok, 详情).

    故意不做"停止托管": 起完就放手, 由使用者自己关(免得误杀手工起的实例)。
    """
    ls = cfg["llama_server"]
    exe = ls["exe"]
    model = ls["model"]
    if not exe or not os.path.isfile(exe):
        return False, f"找不到 llama-server: {exe}"
    if not model or not os.path.isfile(model):
        return False, f"找不到模型: {model}"
    if port_busy(ls["host"], ls["port"]):
        return False, f"{ls['host']}:{ls['port']} 已被占用(可能服务已在跑)"

    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    logdir = os.path.join(root, "tools")
    os.makedirs(logdir, exist_ok=True)
    # 日志名跟着配置的端口走: 换了端口还写进 llama_server_8090.log 会看混
    out_path = os.path.join(logdir, f"llama_server_{ls['port']}.out")
    err_path = os.path.join(logdir, f"llama_server_{ls['port']}.log")

    argv = [exe, "-m", model, "--host", str(ls["host"]),
            "--port", str(ls["port"])] + [str(a) for a in ls["args"]]
    url = f"http://{ls['host']}:{ls['port']}"
    how = None
    try:
        with open(out_path, "wb") as fo, open(err_path, "wb") as fe:
            subprocess.Popen(
                argv, stdout=fo, stderr=fe, cwd=root,
                creationflags=(CREATE_NEW_PROCESS_GROUP | DETACHED_PROCESS
                               | CREATE_BREAKAWAY_FROM_JOB),
            )
        how = "脱离 job 启动"
    except (OSError, ValueError):
        # 不允许 breakaway(父进程在锁死的 job 里): 退回 WMI
        ok, detail = _start_via_wmi(argv, root, out_path, err_path)
        if not ok:
            return False, detail
        how = "WMI 启动"

    deadline = time.time() + timeout
    while time.time() < deadline:
        ok, detail = health(url)
        if ok:
            return True, f"{how}, {url} 已就绪"
        time.sleep(1.0)
    return False, f"{how}, 等了 {int(timeout)}s 仍未就绪(看 {err_path})"


def _start_via_wmi(argv, root, out_path, err_path):
    inner = subprocess.list2cmdline(argv)
    line = (f'cmd /c "{inner}" > "{out_path}" 2> "{err_path}"')
    ps = ("$c = '" + line.replace("'", "''") + "'; "
          "Invoke-CimMethod -ClassName Win32_Process -MethodName Create "
          "-Arguments @{CommandLine=$c} | Out-Null")
    try:
        subprocess.run(["powershell", "-NoProfile", "-NonInteractive", "-Command", ps],
                       check=True, capture_output=True, timeout=30)
    except (subprocess.CalledProcessError, subprocess.TimeoutExpired, OSError) as e:
        return False, f"WMI 启动失败: {e}"
    return True, ""
