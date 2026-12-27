# -*- coding: utf-8 -*-
"""独立部署 / 更新程序（不需要 git）。

给用 GitHub「Download ZIP」下载到本地（没有 .git 文件夹）的目录做一键更新。
只覆盖程序文件，保留本地数据：
    tick_data/、chart_layout.json、chart_rects.json、
    chart_update.json、chart_zip_version.json

用法（在本目录打开 cmd，或双击 deploy.bat）：
    py deploy.py                  检查 + 在线更新（GitHub 最新 main，会先问）
    py deploy.py --zip 文件.zip    用本地 ZIP 包更新（朋友把新 ZIP 发过来时用）
    py deploy.py --check          只检查有没有更新
    py deploy.py --deps           更新后顺便 pip install -r requirements.txt
    py deploy.py --run            更新后启动 chart_app.py
    py deploy.py --dir D:\\xxx     指定要更新的目录（默认：本文件所在目录）
    py deploy.py --token ghp_xxx  保存 GitHub token 到 chart_update.json

private 仓库的在线更新：需要 GitHub token（只读 Contents 权限即可），
写进本目录的 chart_update.json：
    {"github_token": "github_pat_xxxxxxxx"}
（GitHub → Settings → Developer settings → Personal access tokens → Fine-grained
 tokens → 选这个仓库 → Repository permissions → Contents: Read-only）
把仓库设为 public 就免 token 了。

也可以完全不联网更新：让有新版 ZIP 的人（或自己）下载新版 ZIP 发过来，
然后  py deploy.py --zip 新版.zip  （或者双击 deploy.bat 按提示操作）。
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request
import zipfile

DEFAULT_REPO = "SLK-xlw/MT5_Price-Tracking"
DEFAULT_BRANCH = "main"
DEFAULT_API = "https://api.github.com"

CONFIG_FILE = "chart_update.json"
VERSION_FILE = "chart_zip_version.json"

# 更新时保留的本目录顶层名字（本机数据 / 配置 / 版本记录）
KEEP_TOP = {
    "tick_data", ".git", "__pycache__", ".venv", "venv", ".idea", ".vscode",
    "chart_layout.json", "chart_rects.json",
    "chart_update.json", "chart_zip_version.json",
}


# --------------------------------------------------------------------------- #
# 配置 / 版本记录
# --------------------------------------------------------------------------- #
def _base_dir(base=None):
    return os.path.abspath(base or os.path.dirname(os.path.abspath(__file__)))


def load_config(base):
    try:
        # utf-8-sig：记事本 / PowerShell 保存的带 BOM 的 JSON 也能读
        with open(os.path.join(base, CONFIG_FILE), "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def save_config(base, cfg):
    with open(os.path.join(base, CONFIG_FILE), "w", encoding="utf-8") as f:
        json.dump(cfg, f, ensure_ascii=False, indent=2)


def read_version(base):
    try:
        with open(os.path.join(base, VERSION_FILE), "r", encoding="utf-8-sig") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else {}
    except Exception:
        return {}


def _save_version(base, **kw):
    d = read_version(base)
    d.update(kw)
    d["updated_at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(os.path.join(base, VERSION_FILE), "w", encoding="utf-8") as f:
            json.dump(d, f, ensure_ascii=False, indent=2)
    except Exception:
        pass


def _token(cfg):
    return (cfg.get("github_token") or os.environ.get("GITHUB_TOKEN") or "").strip()


# --------------------------------------------------------------------------- #
# GitHub / HTTP
# --------------------------------------------------------------------------- #
def _http_get(url, token=None, timeout=60, as_json=False):
    headers = {
        "User-Agent": "MT5-Price-Tracking-updater",
        "Accept": "application/vnd.github+json" if as_json else "*/*",
    }
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        raw = resp.read()
    if as_json:
        return json.loads(raw.decode("utf-8", "replace"))
    return raw


def _explain_http(e):
    code = getattr(e, "code", None)
    if code == 404:
        return ("GitHub 返回 404：仓库不存在 / 是 private 仓库但没配置有权限的 token"
                "（在 chart_update.json 写 github_token，见 README「ZIP 部署 / 更新」）")
    if code in (401, 403):
        return ("GitHub 拒绝访问（401/403）：github_token 无效、过期，或没有 Contents 读取权限")
    return f"GitHub 请求失败：HTTP {code} {getattr(e, 'reason', '')}"


def github_latest(repo=None, branch=None, token=None, timeout=20):
    """GitHub 上 main 分支最新提交 → {sha, date, message}。"""
    repo = repo or DEFAULT_REPO
    branch = branch or DEFAULT_BRANCH
    url = f"{DEFAULT_API}/repos/{repo}/commits/{urllib.parse.quote(branch)}"
    d = _http_get(url, token=token, timeout=timeout, as_json=True)
    commit = d.get("commit") or {}
    c = commit.get("committer") or commit.get("author") or {}
    msg = (commit.get("message") or "").splitlines()
    return {"sha": d.get("sha") or "", "date": c.get("date") or "",
            "message": msg[0] if msg else ""}


def _github_zip_url(repo=None, branch=None):
    repo = repo or DEFAULT_REPO
    branch = branch or DEFAULT_BRANCH
    return f"{DEFAULT_API}/repos/{repo}/zipball/{urllib.parse.quote(branch)}"


# --------------------------------------------------------------------------- #
# 检查 / 更新
# --------------------------------------------------------------------------- #
def check_for_update(base=None):
    """检查有没有新版 → (state, msg)；state: available / none / error。"""
    base = _base_dir(base)
    cfg = load_config(base)
    zip_path = (cfg.get("zip_path") or "").strip()
    if zip_path:
        if not os.path.isfile(zip_path):
            return "error", f"chart_update.json 里的 zip_path 不存在：{zip_path}"
        try:
            with open(zip_path, "rb") as f:
                h = hashlib.sha256(f.read()).hexdigest()
            mt = time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(zip_path)))
        except Exception as e:
            return "error", f"读取 zip_path 失败：{e}"
        cur = read_version(base)
        if cur.get("zip_sha256") == h:
            return "none", "已是最新（zip_path 里的包已经装过）"
        return "available", f"有新版本：{zip_path}（{mt}）"

    token = _token(cfg)
    repo = cfg.get("github_repo") or DEFAULT_REPO
    branch = cfg.get("branch") or DEFAULT_BRANCH
    try:
        info = github_latest(repo, branch, token)
    except urllib.error.HTTPError as e:
        return "error", _explain_http(e)
    except Exception as e:
        return "error", f"检查更新失败（网络？）：{e}"
    sha = info.get("sha") or ""
    cur = (read_version(base).get("sha") or "").strip()
    if sha and cur == sha:
        return "none", f"已是最新版本（{sha[:7]}）"
    msg = f"有新的更新：{(info.get('date') or '')[:16]}  {info.get('message') or ''}".strip()
    if not cur:
        msg += "（本机没有版本记录，将直接更新）"
    return "available", msg


def apply_update(base=None):
    """执行更新（下载 / 读取 ZIP → 覆盖程序文件）→ (state, msg)。"""
    base = _base_dir(base)
    cfg = load_config(base)
    zip_path = (cfg.get("zip_path") or "").strip()
    if zip_path:
        try:
            with open(zip_path, "rb") as f:
                data = f.read()
        except Exception as e:
            return "error", f"读取 {zip_path} 失败：{e}"
        sha = ""
        zip_sha = hashlib.sha256(data).hexdigest()
        source = zip_path
    else:
        token = _token(cfg)
        repo = cfg.get("github_repo") or DEFAULT_REPO
        branch = cfg.get("branch") or DEFAULT_BRANCH
        try:
            info = github_latest(repo, branch, token)
            data = _http_get(_github_zip_url(repo, branch), token=token, timeout=180)
            sha = info.get("sha") or ""
            zip_sha = ""
            source = f"github:{repo}@{branch}"
        except urllib.error.HTTPError as e:
            return "error", _explain_http(e)
        except Exception as e:
            return "error", f"下载更新失败（网络？）：{e}"
    try:
        n = install_zip_bytes(data, base)
    except Exception as e:
        return "error", f"安装更新失败：{e}"
    _save_version(base, sha=sha, zip_sha256=zip_sha, source=source)
    return "pulled", f"已更新（{n} 个文件/目录）"


def install_zip_bytes(data, base):
    """把 ZIP 包里的程序文件覆盖到 base（保留 KEEP_TOP）。返回复制的顶层条目数。"""
    base = _base_dir(base)
    os.makedirs(base, exist_ok=True)
    with tempfile.TemporaryDirectory(prefix="mt5_update_") as td:
        zpath = os.path.join(td, "update.zip")
        with open(zpath, "wb") as f:
            f.write(data)
        ex = os.path.join(td, "x")
        os.makedirs(ex, exist_ok=True)
        with zipfile.ZipFile(zpath) as zf:
            ex_norm = os.path.normpath(ex)
            for nm in zf.namelist():
                p = os.path.normpath(os.path.join(ex, nm))
                if p != ex_norm and not p.startswith(ex_norm + os.sep):
                    raise ValueError("ZIP 里有非法路径：" + nm)
            zf.extractall(ex)
        entries = os.listdir(ex)
        root = ex
        if len(entries) == 1 and os.path.isdir(os.path.join(ex, entries[0])):
            root = os.path.join(ex, entries[0])   # GitHub ZIP 的顶层目录：xxx-main/
        if not os.path.isfile(os.path.join(root, "chart_app.py")):
            raise ValueError("ZIP 内容不对：里面没有 chart_app.py")
        n = 0
        for name in os.listdir(root):
            if name in KEEP_TOP:
                continue
            src = os.path.join(root, name)
            dst = os.path.join(base, name)
            if os.path.isdir(src):
                shutil.copytree(src, dst, dirs_exist_ok=True)
            else:
                shutil.copy2(src, dst)
            n += 1
        # 旧 __pycache__ 清掉（避免残留旧 .pyc）
        for dirpath, dirnames, _files in os.walk(base):
            if "__pycache__" in dirnames:
                dirnames.remove("__pycache__")
                try:
                    shutil.rmtree(os.path.join(dirpath, "__pycache__"))
                except Exception:
                    pass
        return n


# --------------------------------------------------------------------------- #
# CLI
# --------------------------------------------------------------------------- #
def _ask(prompt, default=True):
    try:
        ans = input(f"{prompt} [{'Y/n' if default else 'y/N'}] ").strip().lower()
    except EOFError:
        return default
    if not ans:
        return default
    return ans in ("y", "yes", "是")


def _run_deps(base):
    req = os.path.join(base, "requirements.txt")
    if not os.path.isfile(req):
        print("没找到 requirements.txt，跳过依赖安装")
        return 1
    print("pip install -r requirements.txt ...")
    import subprocess
    return subprocess.call([sys.executable, "-m", "pip", "install", "-r", req])


def _run_app(base):
    app = os.path.join(base, "chart_app.py")
    if not os.path.isfile(app):
        print("没找到 chart_app.py")
        return False
    import subprocess
    try:
        subprocess.Popen([sys.executable, app], cwd=base)
        return True
    except Exception as e:
        print("启动失败：", e)
        return False


def main(argv=None):
    ap = argparse.ArgumentParser(
        description="MT5 价格追踪 - 独立部署/更新（不用 git，保留本地数据）")
    ap.add_argument("--dir", default=None, help="要更新/部署的目录（默认：deploy.py 所在目录）")
    ap.add_argument("--zip", dest="zip_file", default=None, help="用本地 ZIP 包更新")
    ap.add_argument("--check", action="store_true", help="只检查有没有更新，不安装")
    ap.add_argument("--token", default=None, help="保存 GitHub token 到 chart_update.json")
    ap.add_argument("--deps", action="store_true", help="更新后 pip install -r requirements.txt")
    ap.add_argument("--run", action="store_true", help="更新后启动 chart_app.py")
    ap.add_argument("zip_pos", nargs="?", default=None,
                    help="直接给一个 ZIP 文件路径（等同于 --zip；把 ZIP 拖到 deploy.bat 上就是这种）")
    args = ap.parse_args(argv)
    if not args.zip_file and args.zip_pos:
        args.zip_file = args.zip_pos
    base = _base_dir(args.dir)

    if args.token:
        cfg = load_config(base)
        cfg["github_token"] = args.token.strip()
        save_config(base, cfg)
        print(f"已把 GitHub token 保存到 {os.path.join(base, CONFIG_FILE)}")
        if not (args.check or args.zip_file):
            return 0

    print("目录：", base)
    if not os.path.isfile(os.path.join(base, "chart_app.py")):
        print("提示：这个目录里没有 chart_app.py（全新部署？那在线更新/--zip 会把它装进来）")

    state = ""
    msg = ""
    if args.zip_file:
        zpath = os.path.abspath(args.zip_file)
        try:
            with open(zpath, "rb") as f:
                data = f.read()
        except Exception as e:
            print("读取 ZIP 失败：", e)
            return 1
        try:
            n = install_zip_bytes(data, base)
        except Exception as e:
            print("安装失败：", e)
            return 1
        _save_version(base, zip_sha256=hashlib.sha256(data).hexdigest(), source=zpath)
        print(f"已从本地 ZIP 更新：{zpath}（{n} 个文件/目录）")
        state = "pulled"
    else:
        state, msg = check_for_update(base)
        print(("✔ " if state != "error" else "✘ ") + msg)
        if args.check:
            return 0 if state != "error" else 1
        if state == "error":
            print()
            print("可以把 args.zip_file（新版 ZIP）拿来用：")
            print("    py deploy.py --zip 新版.zip")
            print("也可以配置 GitHub token（private 仓库在线更新需要）：")
            print("    py deploy.py --token github_pat_xxx")
            print("详见 README「ZIP 部署 / 更新」。")
            return 1
        if state == "none":
            print("已是最新，无需更新。想强制重装可用： py deploy.py --zip 新版.zip")
        else:
            if not _ask("现在更新吗？", True):
                return 0
            state, msg = apply_update(base)
            print(msg)
            if state != "pulled":
                return 1

    if state == "pulled":
        if args.deps:
            _run_deps(base)
        if args.run:
            if _run_app(base):
                print("已启动 chart_app.py")
        else:
            print("更新完成，重启 chart_app.py 生效。")
            if not args.deps:
                print("如果依赖有变化：py deploy.py --deps   （或 py -m pip install -r requirements.txt）")
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print("\n已取消")
        sys.exit(130)
