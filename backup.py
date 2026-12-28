#!/usr/bin/env python3
"""
把 Songloft 核心数据（sqlite 数据库热备、插件存储、music-dl 设置/Cookie、有效会话 token）
定时同步到私有 HF Dataset，解决免费 Space 无持久磁盘导致重启/休眠后数据丢失的问题。
使用方式：
  python backup.py restore   # 启动前调用（若本地已有 DB 则跳过）
  python backup.py once      # 立即备份一次
  python backup.py loop      # 常驻循环，定时检测变化后备份
"""
import hashlib
import os
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time

DATA_DIR = os.environ.get("DATA_DIR", "/app/data")
TOKEN = os.environ.get("BACKUP_HF_TOKEN", "").strip()
REPO = os.environ.get("BACKUP_REPO", "").strip() or (
    (os.environ.get("SPACE_AUTHOR_NAME", "") + "/songloft-data") if os.environ.get("SPACE_AUTHOR_NAME") else ""
)
REMOTE_NAME = "backup.tar.gz"


def log(msg):
    print(f"[backup] {msg}", flush=True)


def _api():
    from huggingface_hub import HfApi
    return HfApi(token=TOKEN)


def safe_extract(tar, dest):
    allowed_prefixes = ("songloft.db", "jsplugins/", "jsplugins_data/", ".admin_token", "gmdl/data/settings.db", "gmdl/data/cookies.json")
    for m in tar.getmembers():
        name = m.name
        norm = os.path.normpath(name)
        if norm.startswith("..") or os.path.isabs(norm):
            continue
        if any(norm == p.rstrip("/") or norm.startswith(p) for p in allowed_prefixes):
            tar.extract(m, dest)


def restore():
    if not TOKEN or not REPO:
        log("no BACKUP_HF_TOKEN/REPO configured -> skip restore")
        return
    if os.path.exists(os.path.join(DATA_DIR, "songloft.db")):
        log("local songloft.db already exists -> skip restore")
        return
    os.makedirs(DATA_DIR, exist_ok=True)
    tmp_dl = os.path.join(tempfile.gettempdir(), "songloft_restore.tar.gz")
    try:
        from huggingface_hub import hf_hub_download
        p = hf_hub_download(repo_id=REPO, filename=REMOTE_NAME, repo_type="dataset", token=TOKEN, local_dir=None)
        shutil.copyfile(p, tmp_dl)
        with tarfile.open(tmp_dl, "r:gz") as tf:
            safe_extract(tf, DATA_DIR)
        os.remove(tmp_dl)
        log("restored /app/data from dataset backup")
    except Exception as e:
        log(f"no remote backup or restore failed (fresh start): {e}")


def build_archive(workdir):
    db_src = os.path.join(DATA_DIR, "songloft.db")
    if not os.path.exists(db_src):
        raise RuntimeError("songloft.db not found yet")
    db_dst = os.path.join(workdir, "songloft.db")
    src_conn = sqlite3.connect(f"file:{db_src}?mode=ro", uri=True, timeout=15)
    dst_conn = sqlite3.connect(db_dst)
    try:
        src_conn.backup(dst_conn)
    finally:
        dst_conn.close()
        src_conn.close()

    # jsplugins 目录（插件文件与本地存储）
    js_src = os.path.join(DATA_DIR, "jsplugins")
    if os.path.isdir(js_src):
        shutil.copytree(js_src, os.path.join(workdir, "jsplugins"), ignore=shutil.ignore_patterns("*.log", "node_modules"), dirs_exist_ok=True)

    # 插件持久化存储（MIoT 的登录态/配置、GoMusicDL 配置都在这里）
    jsdata_src = os.path.join(DATA_DIR, "jsplugins_data")
    if os.path.isdir(jsdata_src):
        shutil.copytree(jsdata_src, os.path.join(workdir, "jsplugins_data"), ignore=shutil.ignore_patterns("*.log"), dirs_exist_ok=True)

    for rel in ("gmdl/data/settings.db", "gmdl/data/cookies.json", ".admin_token"):
        s = os.path.join(DATA_DIR, rel)
        if os.path.isfile(s):
            d = os.path.join(workdir, rel)
            os.makedirs(os.path.dirname(d), exist_ok=True)
            try:
                shutil.copy2(s, d)
            except Exception:
                pass

    out = os.path.join(workdir, "out.tar.gz")
    with tarfile.open(out, "w:gz") as tf:
        for name in os.listdir(workdir):
            if name == "out.tar.gz":
                continue
            tf.add(os.path.join(workdir, name), arcname=name)
    h = hashlib.sha256(open(out, "rb").read()).hexdigest()
    return out, h


def do_backup(last_hash):
    workdir = tempfile.mkdtemp(prefix="slbk_")
    try:
        out, h = build_archive(workdir)
        if h == last_hash:
            return last_hash, False
        api = _api()
        api.create_repo(repo_id=REPO, repo_type="dataset", private=True, exist_ok=True)
        api.upload_file(
            path_or_fileobj=out,
            path_in_repo=REMOTE_NAME,
            repo_id=REPO,
            repo_type="dataset",
            commit_message="auto backup",
        )
        log(f"uploaded backup ({os.path.getsize(out)//1024} KB) to {REPO}")
        return h, True
    finally:
        shutil.rmtree(workdir, ignore_errors=True)


def main():
    mode = sys.argv[1] if len(sys.argv) > 1 else "once"
    if mode == "restore":
        restore()
        return
    if not TOKEN or not REPO:
        log("no BACKUP_HF_TOKEN/REPO configured -> backup disabled")
        return
    if mode == "once":
        do_backup("")
        return
    # loop
    time.sleep(45)
    last = ""
    while True:
        try:
            last, _ = do_backup(last)
        except Exception as e:
            log(f"backup failed (will retry): {e}")
        time.sleep(180)


if __name__ == "__main__":
    main()
