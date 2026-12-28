"""Run inside the staged private interpreter. Credentials arrive only on stdin."""

import contextlib
import json
import os
import secrets
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import zipfile
from pathlib import Path


def run(*args, **kw):
    return subprocess.run(args, check=True, **kw)


def write_json(path, value):
    with tempfile.NamedTemporaryFile(
        "w", dir=path.parent, encoding="utf8", delete=False
    ) as out:
        json.dump(value, out, ensure_ascii=False, indent=2)
    os.replace(out.name, path)


def demo(site, package, db):
    target = site / "configs"
    target.mkdir(exist_ok=True)
    for src in (package / "samples_configs").glob("*.json"):
        dest = target / src.name
        if dest.exists():
            continue
        data = json.loads(src.read_text("utf-8-sig"))
        controller = data.setdefault("controller", {})
        controller.update(
            use_database=bool(db),
            gui_enabled=False,
            show_main_gui=False,
            show_journal=False,
        )
        if isinstance(data.get("visualizer"), dict):
            data["visualizer"]["gui_enabled"] = False
        settings = data.setdefault("database", {})
        for key in ("password", "admin_password", "admin_user_name", "user_name"):
            settings.pop(key, None)
        for key in ("database_name", "host_name", "port"):
            if db:
                settings[key] = db[key]
        write_json(dest, data)


def connect(cfg):
    import psycopg2

    return psycopg2.connect(
        host=cfg["host_name"],
        port=int(cfg["port"]),
        dbname=cfg["database_name"],
        user=cfg["user_name"],
        password=cfg["password"],
        connect_timeout=6,
    )


@contextlib.contextmanager
def local_database(archive, site, port):
    """Use a separate service, never attach to or replace an existing cluster."""
    import ctypes

    if not ctypes.windll.shell32.IsUserAnAdmin():
        raise PermissionError(
            "Для установки службы PostgreSQL запустите мастер от имени администратора."
        )
    with socket.socket() as test:
        test.bind(("127.0.0.1", port))
    ident = secrets.token_hex(6)
    name = "EvilEyePG_" + ident
    base = Path(os.environ["ProgramFiles"]) / "EvilEye PostgreSQL" / ident
    data = base / "data"
    ctl = base / "pgsql/bin/pg_ctl.exe"
    password = secrets.token_urlsafe(32)
    cfg = {
        "host_name": "127.0.0.1",
        "port": port,
        "user_name": "postgres",
        "password": password,
        "database_name": "postgres",
    }
    registered = False
    base.mkdir(parents=True)
    try:
        with zipfile.ZipFile(archive) as z:
            z.extractall(base)
        # initdb drops the Administrators SID. Grant its account direct
        # access to only the empty cluster and the one-use password file.
        account = subprocess.check_output(["whoami.exe"], text=True).strip()
        data.mkdir()
        run("icacls", data, "/grant:r", account + ":(OI)(CI)M", "/Q")
        with tempfile.TemporaryDirectory() as temp:
            pw = Path(temp) / "init.txt"
            pw.write_text(password, encoding="ascii")
            run("icacls", temp, "/grant:r", account + ":(OI)(CI)RX", "/Q")
            run("icacls", pw, "/grant:r", account + ":R", "/Q")
            run(
                ctl.with_name("initdb.exe"),
                "-U",
                "postgres",
                "-D",
                data,
                "--pwfile",
                pw,
                "--auth=scram-sha-256",
                "--encoding=UTF8",
                "--locale=C",
            )
        with (data / "postgresql.conf").open("a") as out:
            out.write(f"\nlisten_addresses='127.0.0.1'\nport={port}\n")
        run(
            "icacls",
            data,
            "/inheritance:r",
            "/grant:r",
            "*S-1-5-20:(OI)(CI)M",
            "*S-1-5-32-544:(OI)(CI)F",
            "*S-1-5-18:(OI)(CI)F",
            "/Q",
        )
        run(
            ctl,
            "register",
            "-N",
            name,
            "-D",
            data,
            "-U",
            r"NT AUTHORITY\NetworkService",
            "-S",
            "auto",
        )
        registered = True
        run("sc.exe", "start", name)
        for i in range(12):
            try:
                admin = connect(cfg)
                break
            except Exception:
                if i == 11:
                    raise
                time.sleep(0.5)
        with contextlib.closing(admin):
            admin.autocommit = True
            app_password = secrets.token_urlsafe(32)
            with admin.cursor() as cur:
                cur.execute("CREATE ROLE evileye LOGIN PASSWORD %s", (app_password,))
                cur.execute("CREATE DATABASE evil_eye_db OWNER evileye")
        cfg.update(
            database_name="evil_eye_db", user_name="evileye", password=app_password
        )
        yield cfg
        write_json(
            site / "local-postgresql.json",
            {"service": name, "directory": str(base), "port": port},
        )
    except BaseException:
        if registered:
            subprocess.run(["sc.exe", "stop", name], check=False)
            run(ctl, "unregister", "-N", name)
        shutil.rmtree(base)
        raise


def _populate(site, work, options):
    import onnxruntime as ort
    import torch

    import evileye

    if options["profile"] == "cuda":
        if (
            not torch.cuda.is_available()
            or "CUDAExecutionProvider" not in ort.get_available_providers()
        ):
            raise RuntimeError("CUDA недоступна. Проверьте драйвер или выберите CPU.")
        torch.ones(1, device="cuda").cpu()
    site.mkdir(exist_ok=True, parents=True)
    cred = site / "credentials.json"
    existing = cred.exists()
    # Do not silently adopt a partially deployed or unrelated site.
    if (
        existing
        and not (site / ".evileye-managed").is_file()
        and not options.get("upgrade")
    ):
        raise RuntimeError("Выберите отдельный каталог для новой установки.")
    if not existing and any(site.iterdir()):
        raise RuntimeError("Выберите пустой каталог сайта.")
    if not existing:
        run(
            sys.executable,
            "-I",
            "-X",
            "utf8",
            "-m",
            "evileye.cli_wrapper",
            "deploy",
            cwd=site,
        )
    for kind in ("models", "videos"):
        folder = site / kind
        folder.mkdir(exist_ok=True)
        for src in (work / kind).iterdir():
            if not (folder / src.name).exists():
                shutil.copyfile(src, folder / src.name)
    # Never reconfigure an existing deployment during repair/update.
    if existing:
        return
    mode = options["mode"]
    db = options["database"] if mode == "external" else None
    ctx = (
        local_database(work / "postgresql.zip", site, int(options["database"]["port"]))
        if mode == "local"
        else contextlib.nullcontext(db)
    )
    with ctx as cfg:
        creds = json.loads(cred.read_text("utf-8-sig"))
        if cfg:
            with contextlib.closing(connect(cfg)) as conn, conn.cursor() as cur:
                cur.execute(
                    "SELECT has_schema_privilege(current_user,'public','CREATE')"
                )
                if not cur.fetchone()[0]:
                    raise RuntimeError("Нет права CREATE в схеме public.")
            creds["database"] = dict(cfg, admin_user_name="", admin_password="")
        demo(site, Path(evileye.__file__).parent, cfg)
        write_json(cred, creds)
        (site / ".evileye-managed").touch()


def setup(site, work, options):
    if (site / "credentials.json").exists():
        return _populate(site, work, options)
    # A failed connection must not turn a partial site into an upgrade.
    if site.exists() and any(site.iterdir()):
        raise RuntimeError("Выберите пустой каталог сайта.")
    site.parent.mkdir(parents=True, exist_ok=True)
    stage = Path(tempfile.mkdtemp(prefix=".evileye-", dir=site.parent))
    try:
        # Windows inherits the profile ACL. Keep credentials and temporary
        # model settings private even under a shared custom parent.
        if os.name == "nt":
            account = subprocess.check_output(["whoami.exe"], text=True).strip()
            run(
                "icacls",
                stage,
                "/inheritance:r",
                "/grant:r",
                account + ":(OI)(CI)F",
                "*S-1-5-18:(OI)(CI)F",
                "*S-1-5-32-544:(OI)(CI)F",
                "/Q",
            )
        os.environ["EVILEYE_SITE_DIR"] = str(stage)
        _populate(stage, work, options)
        if site.exists():
            site.rmdir()
        stage.rename(site)
    finally:
        if stage.exists():
            shutil.rmtree(stage)


if __name__ == "__main__":
    setup(Path(sys.argv[1]), Path(sys.argv[2]), json.load(sys.stdin))
