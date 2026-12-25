"""构建、打包并发布 B站加班姬。

对外接口（gh_action.py 与 CI 依赖）:
    build(qiniu_status, manager, nuitka, upload_status) -> None
    create_version(full=False) -> str
    compress(folder, output=None, parent=False) -> bool
"""

import datetime
import json
import os
import re
import shutil
import subprocess
import sys
import time
import traceback
import zipfile
from pathlib import Path
from zoneinfo import ZoneInfo

from libs import hash_utils
from version import base_version

CN_TZ = ZoneInfo("Asia/Shanghai")

# 强制 stdout/stderr 使用 UTF-8，避免 Windows 控制台默认 cp1252 打印中文失败
for _stream in (sys.stdout, sys.stderr):
    if hasattr(_stream, "reconfigure"):
        _stream.reconfigure(encoding="utf-8", errors="replace")

SCP_RETRY_TIMES = 3
SCP_TIMEOUT = 120
# 这些字样说明是认证/私钥问题，重试不会改变结果
SCP_AUTH_ERROR_KEYWORDS = (
    "Permission denied",
    "no such identity",
    "Load key",
    "invalid format",
    "Too many authentication failures",
    "Host key verification failed",
)


def _qiniu_client():
    """延迟导入 qiniu：只有真正上传时才需要它。"""
    from qiniu import Auth, etag, put_file

    return Auth, etag, put_file


def scp_upload(files: list[Path], target: str, key_file: Path, label: str) -> bool | None:
    """用 scp 上传文件。

    返回值：True=成功；None=未配置目标地址，按“无需上传”跳过；False=失败。
    """
    if not target:
        print(f"未配置 {label} 的目标地址，跳过上传")
        return None

    if not key_file.exists():
        print(f"上传{label}失败：SSH 私钥不存在 {key_file}")
        print("请检查 GitHub Secrets 中该用途的私钥是否已配置（配置后由 gh_action.setup_ssh_key 写入）")
        return False

    command = [
        "scp",
        "-o", "StrictHostKeyChecking=no",
        "-o", "UserKnownHostsFile=/dev/null",
        "-o", "BatchMode=yes",
        "-o", "ConnectTimeout=15",
        "-o", "ServerAliveInterval=15",
        "-o", "ServerAliveCountMax=4",
        "-i", str(key_file),
        "--",
        *(str(file) for file in files),
        target,
    ]

    for attempt in range(1, SCP_RETRY_TIMES + 1):
        try:
            result = subprocess.run(
                command,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=SCP_TIMEOUT,
            )
        except subprocess.TimeoutExpired:
            print(f"第 {attempt} 次上传{label}超时（超过 {SCP_TIMEOUT} 秒）")
        except OSError as e:
            print(f"第 {attempt} 次上传{label}失败：{e}")
        else:
            if result.returncode == 0:
                print(f"已上传{label}到服务器：{target.rsplit(':', 1)[-1]}")
                return True
            print(f"第 {attempt} 次上传{label}失败（退出码 {result.returncode}）")
            if result.stdout.strip():
                print(f"scp 输出：{result.stdout.strip()}")
            if result.stderr.strip():
                print(f"scp 错误：{result.stderr.strip()}")
            if result.returncode == 255:
                print("退出码 255 一般是 SSH 层问题：私钥未授权、主机/端口/用户名有误或网络不可达")
                if any(keyword in result.stderr for keyword in SCP_AUTH_ERROR_KEYWORDS):
                    print("检测到认证/私钥问题，重试不会有不同结果，直接结束")
                    break

        if attempt < SCP_RETRY_TIMES:
            time.sleep(attempt * 3)

    print(f"上传{label}失败")
    return False


def upload(localfile, file_path, version="v1"):
    """上传单个文件到七牛云。失败只打印日志，不中断构建。"""
    try:
        Auth, etag, put_file = _qiniu_client()
        data = _env_data(need_qiniu=True)
        q = Auth(data["qiniu_access_key"], data["qiniu_secret_key"])
        token = q.upload_token(data["bucket_name"], file_path, 3600)
        ret, _ = put_file(token, file_path, localfile, version=version)
        assert ret["key"] == file_path, f"返回key不匹配: {ret['key']} != {file_path}"
        assert ret["hash"] == etag(localfile), f"返回hash不匹配: {ret['hash']} != {etag(localfile)}"
        print("上传七牛云成功！")
    except Exception:
        print("上传七牛云失败！")
        print(traceback.format_exc())


def compress(folder, output=None, parent=False):
    """把目录打成 zip。parent=True 时连目录名一起打包（更新包需要的结构）。"""
    folder = Path(folder)
    if not folder.is_dir():
        print(f"错误：'{folder}' 不是有效的文件夹")
        return False

    if output is None:
        output = f"{folder.name}.zip"

    with zipfile.ZipFile(output, "w", zipfile.ZIP_DEFLATED) as zipf:
        if parent:
            for root, _dirs, files in os.walk(folder):
                for file in files:
                    file_path = os.path.join(root, file)
                    zipf.write(file_path, os.path.relpath(file_path, folder.parent))
        else:
            for item in folder.rglob("*"):
                if item.is_file():
                    zipf.write(item, item.relative_to(folder))

    print(f"成功压缩到 '{output}'")
    return True


def _env_data(need_qiniu: bool = False) -> dict:
    """读取 env.py 的 get_key()；need_qiniu=True 时才要求七牛云字段齐全。"""
    try:
        import env
    except ImportError as e:
        raise RuntimeError(f"未找到 env.py：{e}") from e

    data = env.get_key()
    if need_qiniu:
        for key in ("qiniu_access_key", "qiniu_secret_key", "bucket_name"):
            if not data.get(key):
                raise RuntimeError(f"env.py 的 get_key() 缺少字段：{key}")
    return data


def _verify_exe(path: Path, hint: str):
    if not path.exists():
        raise FileNotFoundError(f"未找到编译产物 {path}，请检查上方构建日志（{hint}）")
    print(f"编译产物确认存在：{path}")


def build(qiniu_status: str = "y", manager: str = "uv", nuitka: str = "n", upload_status: str = "y"):
    """构建、打包并上传。

    qiniu_status: 是否上传七牛云，y/n
    manager: 包管理器，poetry 或 uv
    nuitka: y 用 Nuitka 编译，n 用 PyInstaller
    upload_status: 是否 scp 上传服务器，y/n
    """
    version = create_version(True)
    product_version = create_product_version()

    # Nuitka 分支只清理 dist/start（保留 .nuitka-cache 与上一次的 zip）；
    # PyInstaller 分支清理 build/dist 全部产物，dist/start 由 PyInstaller 自己创建
    # （这里不能提前 mkdir，否则非交互环境下 PyInstaller 会以「输出目录非空」直接退出）。
    if nuitka == "y":
        shutil.rmtree(Path("dist", "start"), ignore_errors=True)
        Path("dist", "start").mkdir(parents=True, exist_ok=True)
    else:
        for directory in ("build", "dist"):
            shutil.rmtree(Path(directory), ignore_errors=True)

    # 缓存目录：本地未设置时用仓库根的 .nuitka-cache（CI 同路径）。
    # 不放 dist 下——PyInstaller 分支会 rmtree('dist') 连缓存一起删掉。
    os.environ.setdefault("NUITKA_CACHE_DIR", ".nuitka-cache")

    if manager not in ("poetry", "uv"):
        raise ValueError(f"不支持的包管理器：{manager}")

    if nuitka == "y":
        # 编译参数在 pyproject.toml 的 [tool.nuitka]，--project 读取；
        # 这里只传每次构建都会变的 product-version。--mode=onefile 是 --project 的硬性要求。
        nuitka_flags = ["--project", "--mode=onefile", f"--product-version={product_version}"]
        cmd = (
            ["poetry", "run", "python", "-m", "nuitka", *nuitka_flags]
            if manager == "poetry"
            else [manager, "run", "nuitka", *nuitka_flags]
        )
        start_time = time.time()
        subprocess.run(cmd, check=True)
        print(f"Nuitka编译完成，耗时{time.time() - start_time:.2f}秒")
        _verify_exe(Path("dist", "start.exe"), "Nuitka 编译失败")
        shutil.copy(Path("dist", "start.exe"), Path("dist", "start", "start.exe"))
    else:
        cmd = (
            ["poetry", "run", "python", "package.py"]
            if manager == "poetry"
            else [manager, "run", "package.py"]
        ) + ["--name", "start", "--windowed", "--icon", "static/logo.ico", "main.py"]
        subprocess.run(cmd, check=True)
        _verify_exe(Path("dist", "start", "start.exe"), "PyInstaller 打包失败")

    # 运行期资源
    shutil.copy("check_runtime.ps1", Path("dist", "start", "check_runtime.ps1"))
    shutil.copy("LICENSE", Path("dist", "start", "LICENSE"))
    shutil.copytree("static", Path("dist", "start", "static"), dirs_exist_ok=True)
    shutil.copytree("locales", Path("dist", "start", "locales"), dirs_exist_ok=True)

    data_dir = Path("dist", "start", "data")
    data_dir.mkdir(parents=True, exist_ok=True)
    for name in ("guard-level-3.png", "guard-level-2.png", "guard-level-1.png", "latiao.png"):
        shutil.copy(Path("data", name), data_dir / name)

    avatar_cache = Path("data", "bili_img.json")
    if avatar_cache.exists():
        shutil.copy(avatar_cache, data_dir / "bili_img.json")
    else:
        print("没有找到头像缓存文件，跳过复制")

    # 完整包：start/ 目录内容直接打包
    if compress(Path("dist", "start"), Path("dist", "bili_travail.zip")):
        shutil.copy(Path("dist", "bili_travail.zip"), Path("dist", f"B站加班姬_{version}.zip"))

    # 更新包：整体放进 update/ 目录，服务端 robocopy update ./ 覆盖安装。
    # 先清掉上次中断可能残留的 dist/update，否则 copytree 会 FileExistsError。
    shutil.rmtree(Path("dist", "update"), ignore_errors=True)
    shutil.copytree(Path("dist", "start"), Path("dist", "update"))
    # 更新包里不能带头像缓存：用户本地已缓存的头像会被构建时的快照覆盖掉
    (Path("dist", "update", "data", "bili_img.json")).unlink(missing_ok=True)
    if compress(Path("dist", "update"), Path("dist", f"{version}.zip"), True):
        shutil.copy(Path("dist", f"{version}.zip"), Path("dist", "update.zip"))
    shutil.rmtree(Path("dist", "update"))

    for file in Path("dist").glob("*.zip"):
        hash_utils.get_hash(file, save=True)

    if qiniu_status in ("y", ""):
        upload(Path("dist", f"{version}.zip"), f"bili_travail/update/{version}.zip", "v1")
        upload(Path("dist", f"{version}.sha256"), f"bili_travail/update/{version}.sha256", "v1")

    if upload_status in ("y", ""):
        env_data = _env_data()
        # 上传失败一律中断：服务器没收到更新包就不该继续发布 Release。
        failed = []
        if scp_upload(
            [Path("dist", "update.zip"), Path("dist", "update.sha256")],
            env_data.get("scp_url", ""),
            Path(Path.home(), ".ssh", "id_rsa"),
            "更新包",
        ) is False:
            failed.append("更新包（scp_url + id_rsa）")

        # changelog.json / version.json 走独立密钥（version_url + version_id_rsa）
        if scp_upload(
            [Path("changelog.json"), Path("version.json")],
            env_data.get("version_url", ""),
            Path(Path.home(), ".ssh", "version_id_rsa"),
            "版本信息",
        ) is False:
            failed.append("版本信息（version_url + version_id_rsa）")

        if failed:
            raise RuntimeError(
                "上传失败，中断工作流："
                + "、".join(failed)
                + "。请确认服务器 authorized_keys 含对应公钥，且目标地址与用户名正确"
            )


def create_version(full: bool = False):
    """生成版本号，写入 version.json 与 env.py 的 version 字段。"""
    version = datetime.datetime.now(CN_TZ).strftime("%m%d%H")
    version_info = {"version": f"{base_version}.{version}"}

    with open("version.json", "w", encoding="utf-8") as f:
        json.dump(version_info, f, ensure_ascii=False, indent=4)

    # env.py 可能尚不存在（首次构建由 no_env 创建），此时只写 version.json
    if Path("env.py").exists():
        with open("env.py", "r", encoding="utf-8") as f:
            content = f.read()
        content = re.sub(r'"version": *"[^"]*"', f'"version": "{version}"', content)
        with open("env.py", "w", encoding="utf-8") as f:
            f.write(content)

    return version_info["version"] if full else version


def create_product_version():
    """Nuitka 的 product-version：4 段、每段 0-65535、无前导零。"""
    now = datetime.datetime.now(CN_TZ)
    return f"{base_version}.{now.month * 100 + now.day}.{now.hour}"


def create_env_file(key_id, key_secret, app_id):
    version = create_version()
    access_key = input("请输入七牛云ACCESS_KEY：")
    secret_key = input("请输入七牛云SECRET_KEY：")
    bucket_name = input("请输入七牛云存储空间名（bucket）：")
    scp_url = input("请输入SCP服务器URL（例：user@host:/path/），留空为无需上传：")
    version_url = input("请输入版本信息SCP服务器URL（例：user@host:/path/），留空为无需推送：")

    with open("env.py", "w+", encoding="utf-8") as f:
        f.write(
            f"""def get_key():
    return {{
        "ACCESS_KEY_ID": "{key_id}",
        "ACCESS_KEY_SECRET": "{key_secret}",
        "APP_ID": {app_id},
        "qiniu_access_key": "{access_key}",
        "qiniu_secret_key": "{secret_key}",
        "bucket_name": "{bucket_name}",
        "scp_url": "{scp_url}",
        "version_url": "{version_url}",
        "version": "{version}"
    }}"""
        )


def no_env(qiniu_status: str = "y", manager: str = "uv", nuitka: str = "n", upload_status: str = "y"):
    key_id = input("请输入开放平台ACCESS_KEY_ID：")
    key_secret = input("请输入开放平台ACCESS_KEY_SECRET：")
    app_id = input("请输入开放平台APP_ID：")
    create_env_file(key_id, key_secret, app_id)
    build(qiniu_status.lower(), manager, nuitka.lower(), upload_status.lower())


def _ask(prompt: str, default: bool) -> bool:
    """y/n 问答，空输入取默认值；无法识别的输入重新询问。"""
    suffix = "y" if default else "n"
    while True:
        answer = input(f"{prompt}(y/n), 默认为{suffix}：").strip().lower()
        if not answer:
            return default
        if answer in ("y", "yes"):
            return True
        if answer in ("n", "no"):
            return False
        print("输入无效，请输入 y 或 n")


def run():
    manager = "poetry" if sys.argv[-1] == "poetry" else "uv"
    if not _ask(f"包管理器为{manager}，是否确认？", True):
        print("请重新运行并输入正确的包管理器")
        return

    use_nuitka = _ask("是否使用 Nuitka 编译？", False)
    if use_nuitka:
        print(f"将使用Nuitka编译，目录：{Path('dist', 'start')}")
        print("Nuitka编译较慢，请耐心等待...")
    else:
        print(f"将使用PyInstaller打包，目录：{Path('dist', 'start')}")

    qiniu_status = _ask("是否需要上传到七牛云？", True)
    upload_status = _ask("是否需要上传到服务器？", True)

    args = (
        "y" if qiniu_status else "n",
        manager,
        "y" if use_nuitka else "n",
        "y" if upload_status else "n",
    )

    if Path("env.py").exists() and _ask("检测到已有 env.py 文件，是否使用？", True):
        build(*args)
    else:
        no_env(*args)


if __name__ == "__main__":
    run()
