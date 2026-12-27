# Обновление служб EvilEye на 10.245.1.2

Часть [процедуры выпуска](../PRODUCTION.ru.md). Все блоки выполняет оператор в **одном Bash от user на .2** после согласования окна. Это отдельные этапы с проверкой результата. При ошибке остановиться. Не запускать документ целиком и не использовать `sudo`. До переключения сохранить копию обеих инструкций вне рабочей копии Git, чтобы они остались доступны после отката.

База проверки — `develop` на `dbea4e70`, рабочий каталог `/home/user/EvilEyeDeploy`, editable-установка из `/home/user/EvilEye`. Исходное состояние для этой процедуры — два процесса API в `evileye.service` и обработчик с тремя непрерывными записями в отдельном `evileye-run-poly-cameras-gst.scope`. В старой версии CLI `pipeline start --detach` может жить до выхода обработчика, на момент проверки его держал `evileye-recovery-launch-20261226.service`. Команды выполняет пользователь ОС `user`. Параметр `--user` у `systemctl` и `systemd-run` выбирает его менеджер служб. Имя пользователя в этот параметр не передают.

**Штатный запуск службы может запустить камеры.** В `dbea4e70` и `6414ad9` параметр `server --config` включает автозапуск. Для существующего файла `server.py` передаёт содержимое в `mgr.create`, который заново записывает JSON с другим форматированием. Затем `mgr.start` может создать `process.py` внутри `evileye.service`. Если обнаружена такая группа, прервите процедуру до отдельной проверки владельца и плана остановки. Не останавливайте всю службу вместе с открытыми MP4 и не добавляйте второй обработчик. При обновлении и откате ниже API запускается однократно без `--config`. Обычные последующие старты сохраняют автозапуск.

**Возможен пропуск записи.** На старой версии после SIGTERM оставались нечитаемые незавершённые MP4. Остановка ниже привязана к общей ротации трёх потоков. Даже тогда конец новых файлов и интервал до возобновления записи могут быть потеряны. Если пропуск недопустим, отложить работы до организации резервной записи. На время окна исключить параллельный запуск, действия операторов в API, изменение конфигурации, плановый перезапуск и перезагрузку хоста. Не выполнять установщики службы или таймеров, `prod up/down`, `watchdog-check`, `one_time_disk_cleanup.sh`. Установщик сразу активирует таймеры, а проверка watchdog может перезапустить обработку.

## 1. До остановки

В основной инструкции уже созданы закрытый каталог `$STAGE` вне сайта и репозитория и три файла `config.{before,preview,rollback}.json`. Здесь и далее используются имена с префиксом `EE_`. После переподключения повторно определить переменные и функции, используя **тот же** `STAGE`. Резервную копию повторно не создавать.

~~~bash
set -euo pipefail
umask 077
: "${STAGE:?укажите каталог этого выпуска}"
: "${BASE:?укажите исходный коммит}" "${TARGET:?укажите целевой коммит}"
EE_SITE=/home/user/EvilEyeDeploy
EE_REPO=/home/user/EvilEye
EE_MON=$EE_SITE/monitor
EE_CFG=poly-cameras-gst.json
EE_FILE=$EE_SITE/configs/$EE_CFG
EE_BIN=/home/user/.local/bin/evileye
EE_BAK=$STAGE/svc
EE_USER=$HOME/.config/systemd/user
EE_RUNTIME=/run/user/$(id -u)
EE_DROP_DIR=$EE_RUNTIME/systemd/user/evileye.service.d
EE_DROP=$EE_DROP_DIR/90-evileye-upgrade.conf
EE_API_CMD="$EE_BIN server --host 0.0.0.0 --port 8181 --no-reload"
EE_SCOPE=evileye-run-poly-cameras-gst.scope
EE_TIMERS=(evileye-{watchdog,event-health,morning-report}.timer)
EE_JOBS=(evileye-{watchdog,event-health,morning-report}.service)
EE_UNITS=(evileye.service "${EE_TIMERS[@]}" "${EE_JOBS[@]}")
EE_SCRIPTS=(common.sh health_check.sh event_health.sh restart_evileye.sh
            collect_incident.sh collect_memory_snapshot.sh daily_report.sh
            morning_report.sh start_evileye_gui.sh)
export DEPLOY_DIR=$EE_SITE MONITOR_DIR=$EE_MON CONFIG_NAME=$EE_CFG EVILEYE_SITE_DIR=$EE_SITE
ee_ctl() { systemctl --user "$@"; }
ee_prop() {
    local value
    value=$(ee_ctl show evileye.service -p "$1" --value) || return 1
    [[ $value == "$2" ]]
}
ee_original_api() {
    local unit=$EE_USER/evileye.service
    [[ $(id -un) == user && ${XDG_RUNTIME_DIR:-} == "$EE_RUNTIME" ]]
    [[ $(stat -c '%U:%a' "$EE_RUNTIME") == user:700 ]]
    [[ $(realpath -m "$EE_DROP_DIR") == "$EE_DROP_DIR" && ! -e $EE_DROP_DIR && ! -L $EE_DROP_DIR ]]
    [[ -f $unit && ! -L $unit && $(stat -c '%U:%h' "$unit") == user:1 ]]
    ee_prop FragmentPath "$unit"
    ee_prop DropInPaths ''
    ee_prop NeedDaemonReload no
    ee_prop Type simple
    ee_prop WorkingDirectory "$EE_SITE"
    ee_prop ExecStartPre ''
    ee_prop ExecStartPost ''
    ee_prop Restart on-failure
    ee_prop KillMode control-group
    [[ $(grep -c '^[[:space:]]*ExecStart[[:space:]]*=' "$unit") == 1 ]]
    grep -Fxq -e "ExecStart=$EE_API_CMD --config configs/$EE_CFG" \
              -e "ExecStart=$EE_API_CMD --config $EE_FILE" "$unit"
}
ee_guard() { (cd "$EE_SITE" && /usr/bin/python3 -m evileye.deploy_monitor.linux_watchdog "$@"); }
ee_api() {
    curl -fsS --noproxy '*' --max-time 4 --retry 15 --retry-delay 2 --retry-connrefused \
        http://127.0.0.1:8181/ready | /usr/bin/python3 -c \
        'import sys,json; sys.exit(json.load(sys.stdin).get("status") != "ok")'
}
ee_quiet() {
    local u
    for u in "${EE_TIMERS[@]}" "${EE_JOBS[@]}"; do
        [[ $(ee_ctl show "$u" -p ActiveState --value) == inactive ]]
    done
}
ee_pause() {
    ee_ctl stop "${EE_TIMERS[@]}"
    local u
    for u in "${EE_JOBS[@]}"; do
        timeout 120 bash -ec 'while [[ $(systemctl --user show "$1" -p ActiveState --value) =~ ^(activating|active|deactivating)$ ]]; do sleep 2; done' _ "$u"
    done
    ee_quiet
}
ee_free() {
    local rows
    rows=$(ee_ctl list-units --all --no-legend --plain --no-pager \
        'evileye-run*.scope' 'evileye-recovery-launch-*.service' 'evileye-upgrade-launch-*.service') || return 1
    [[ -z $rows ]] || return 1
    /usr/bin/python3 -B - "$EE_FILE" <<'PY'
import os, psutil, sys
from pathlib import Path
for p in psutil.process_iter(["uids", "cmdline"]):
    a = p.info["cmdline"] or []
    if not p.info["uids"] or p.info["uids"].effective != os.getuid():
        continue
    if any("evileye" in s for s in a[:3]) and any(Path(s).name == Path(sys.argv[1]).name for s in a):
        if any(s.endswith(("process.py", "process_wrapper", "evileye.process")) for s in a[:3]) or "run" in a or "pipeline" in a:
            raise SystemExit("pipeline or launcher still present")
PY
}
ee_check_code() {
    (cd "$EE_SITE" && /usr/bin/python3 -B -c \
        'from pathlib import Path; import evileye,sys; sys.exit(Path(evileye.__file__).resolve().parent != Path(sys.argv[1]) / "evileye")' "$EE_REPO")
}
ee_port_free() {
    /usr/bin/python3 -B -c 'import psutil,sys; sys.exit(any(
        c.status == psutil.CONN_LISTEN and c.laddr.port == 8181 for c in psutil.net_connections("tcp")))'
}
~~~

Сверить раскладку, доступное место, иноды, путь интерпретатора и права. Любое отличие владельца, путей или состава юнитов требует отдельной сверки. Команды не выводят токены или содержимое конфигурации.

~~~bash
[[ $(id -un) == user && $HOME == /home/user && $(loginctl show-user user -p Linger --value) == yes ]]
[[ $BASE == dbea4e70* && $(git -C "$EE_REPO" rev-parse HEAD) == "$BASE" ]]
[[ $(stat -c '%U:%a' "$STAGE") == user:700 && ! -L $STAGE ]]
[[ $(stat -c '%U:%G:%a:%h' "$EE_FILE") == user:user:600:1 && ! -L $EE_FILE ]]
[[ $(command -v evileye) == "$EE_BIN" && -x $EE_BIN ]]
command -v ffmpeg ffprobe systemd-run
mountpoint -q /media/user/Data8
df -h /media/user/Data8 /dev/shm "$EE_SITE" "$STAGE"
df -i /media/user/Data8 /dev/shm "$EE_SITE"
ee_check_code
ee_api
for u in "${EE_UNITS[@]}"; do
    [[ $(ee_ctl show "$u" -p FragmentPath --value) == "$EE_USER/$u" ]]
    [[ -z $(ee_ctl show "$u" -p DropInPaths --value) && ! -L $EE_USER/$u ]]
    ee_ctl show "$u" -p Id -p WorkingDirectory -p KillMode -p ActiveState -p UnitFileState
done
for u in evileye.service "${EE_TIMERS[@]}"; do
    ee_ctl is-enabled "$u"
    ee_ctl is-active "$u"
done
for u in "${EE_JOBS[@]}"; do
    [[ $(ee_ctl show "$u" -p KillMode --value) == process ]]
    grep -Fxq "WorkingDirectory=$EE_SITE" "$EE_USER/$u"
    for v in "DEPLOY_DIR=$EE_SITE" "MONITOR_DIR=$EE_MON" "CONFIG_NAME=$EE_CFG"; do
        grep -Fq "$v" "$EE_USER/$u"
    done
done
ee_original_api
grep -Fxq "ExecStart=$EE_MON/scripts/health_check.sh" "$EE_USER/evileye-watchdog.service"
grep -Fxq "ExecStart=/bin/bash $EE_MON/scripts/event_health.sh" "$EE_USER/evileye-event-health.service"
grep -Fxq "ExecStart=$EE_MON/scripts/morning_report.sh" "$EE_USER/evileye-morning-report.service"
ee_ctl show-environment | grep '^PATH='
ee_ctl list-units 'evileye*' --no-legend --plain --no-pager | awk '{print $1,$2,$3,$4}'
cmp "$STAGE/config.before.json" "$EE_FILE"
~~~

В PATH пользовательского systemd должны разрешаться `/home/user/.local/bin/evileye` и `/usr/bin/python3`. Старые юниты без `EVILEYE_WATCHDOG_PYTHON` используют `python3`. На проверенном узле достаточно обновить исполняемые скрипты. Семь постоянных юнитов, их права и ссылки включения остаются без изменений.

~~~bash
mkdir -m 700 "$EE_BAK" "$EE_BAK/units"
for u in "${EE_UNITS[@]}"; do cp -a -- "$EE_USER/$u" "$EE_BAK/units/"; done
cp -a -- "$EE_MON/scripts" "$EE_MON/systemd" "$EE_MON/watchdog_install.json" \
    "$EE_SITE/.evileye_service.json" "$EE_BAK/"
(cd "$EE_BAK" && sha256sum units/* scripts/*.sh ../config.{before,preview,rollback}.json >SHA256SUMS)
for f in "${EE_SCRIPTS[@]}"; do
    [[ -f $EE_MON/scripts/$f && ! -L $EE_MON/scripts/$f ]]
    if [[ $f != event_health.sh ]]; then cmp "$EE_REPO/deploy/monitor/scripts/$f" "$EE_MON/scripts/$f"; fi
done
(cd "$EE_MON/scripts" && sha256sum -c - <<'HASH'
ef7125b3b7e0655153d0b94d6bba7bbc0a6a470f69a9e24346b93826b24d05d9  event_health.sh
94a6012e5e953a74c367080292edfc4cc351e8be632eb55ec557b0ae15900272  install_timer.sh
HASH
)
~~~

На `.2` есть две локальные версии. Старый `event_health.sh` отсутствует в Git на `dbea4e70` и заменяется для совместимости с новым watchdog. Его режим `0664` подходит для запуска через `/bin/bash`. Локальный `install_timer.sh` остаётся на месте, его не запускать. Текущие `monitor/*.json`, скрытые счётчики, блокировки, логи и инциденты нельзя переносить из резервной копии поверх живого состояния.

## 2. Подготовить адресную остановку и проверку записи

Сохранить проверку один раз в закрытом каталоге окна. На этом узле три источника работают в потоках `process.py`. Проверка рассчитана на его открытые файлы в `Streams`. При изменении схемы или структуры путей она завершится ошибкой. Для оценки закрытых сегментов проверяются длительность и декодирование по одному кадру в начале и у конца каждого файла. Это выборочная проверка.

~~~bash
(set -C; cat >"$EE_BAK/owner.py" <<'PY'
import os, psutil, signal, subprocess, sys, time
from pathlib import Path

site = Path("/home/user/EvilEyeDeploy")
repo = Path("/home/user/EvilEye/evileye")
streams = Path("/media/user/Data8/EvilEyeData/Streams")
cfg = site / "configs/poly-cameras-gst.json"
scope = "evileye-run-poly-cameras-gst.scope"

def require(ok, text):
    if not ok:
        raise SystemExit(text)

def group(unit):
    cg = subprocess.check_output(["systemctl", "--user", "show", unit,
                                  "-p", "ControlGroup", "--value"], text=True).strip()
    require(cg.endswith("/" + unit), "unexpected cgroup")
    return [Path("/proc") / p for p in (Path("/sys/fs/cgroup" + cg) / "cgroup.procs").read_text().split()]

def args(p):
    require(p.stat().st_uid == os.getuid() and (p / "cwd").resolve() == site, "foreign owner or cwd")
    return (p / "cmdline").read_bytes().decode().rstrip("\0").split("\0")

def check_api(standalone=False):
    main = subprocess.check_output(["systemctl", "--user", "show", "evileye.service",
                                    "-p", "MainPID", "--value"], text=True).strip()
    common = ["--host", "0.0.0.0", "--port", "8181"]
    cli = ["/home/user/.local/bin/evileye", "server", *common, "--no-reload"]
    server = [str(repo / "server.py"), *common, "--log-level", "info", "--no-reload"]
    tails = [[]]
    if not standalone:
        tails.extend([["--config", "configs/" + cfg.name], ["--config", str(cfg)]])
    members = {}
    for p in group("evileye.service"):
        members[p.name] = args(p)[1:]
    require(len(members) == 2 and main in members, "unexpected API group, check autorun")
    child = next(pid for pid in members if pid != main)
    require(psutil.Process(int(child)).ppid() == int(main), "unexpected server parent")
    require(any(members[main] == cli + t and members[child] == server + t for t in tails),
            "unexpected API argv or config")

def pipeline():
    expected = [str(repo / "process.py"), "--config", str(cfg), "--no-gui", "--no-autoclose"]
    matches = [p for p in group(scope) if args(p)[1:] == expected]
    require(len(matches) == 1, "expected exactly one pipeline in scope")
    return matches[0]

def opened(p):
    out = {}
    for fd in (p / "fd").iterdir():
        try:
            path = fd.readlink()
        except FileNotFoundError:
            continue
        if path.is_relative_to(streams) and path.suffix.lower() == ".mp4":
            require(path.resolve() == path, "unexpected link")
            key = path.parent.name
            if key in out and out[key] != path:
                return {}
            out[key] = path
    return out

def verify_closed(path):
    before = path.stat()
    duration = subprocess.check_output(["ffprobe", "-v", "error", "-show_entries", "format=duration",
        "-of", "csv=p=0", str(path)], timeout=4)
    require(float(duration) > 0, "invalid duration")
    for seek in ([], ["-sseof", "-3"]):
        data = subprocess.check_output(["ffmpeg", "-nostdin", "-v", "error", "-xerror", "-threads", "1",
            *seek, "-i", str(path), "-map", "0:v:0", "-frames:v", "1",
            "-f", "framemd5", "-"], timeout=8)
        require(any(line.startswith(b"0,") for line in data.splitlines()), "no decoded frame")
    require(path.stat().st_mtime_ns == before.st_mtime_ns, "segment still changing")
    print(path, float(duration), "s, decoded", flush=True)

action = sys.argv[1]
if action in {"api", "api-only"}:
    check_api(standalone=action == "api-only")
    sys.exit(0)
require(action in {"inspect", "rotate-stop", "verify", "heartbeat", "diagnostics"}, "unsupported action")
p = pipeline()
fd = os.pidfd_open(int(p.name))
require(pipeline() == p, "PID changed")
if action == "diagnostics":
    check_api(standalone=True)
    env = (p / "environ").read_bytes().split(b"\0")
    require(b"EVILEYE_PERF_DIAG=1" in env and b"EVILEYE_PERF_DIAG_EVERY=25" in env,
            "missing pipeline diagnostics")
    print("diagnostics enabled for PID", p.name)
    sys.exit(0)
old = opened(p)
require(len(old) == 3, "expected three open MP4")
print("PID", p.name, *old.values(), sep="\n", flush=True)
if action == "heartbeat":
    import json
    def sample():
        v = json.loads((site / "monitor/event_heartbeat.json").read_text())
        age = time.time() - v["updated_at"]
        require(v["pid"] == int(p.name) and not v.get("failures") and 0 <= age < 30, "invalid heartbeat")
        return v["updated_at"]
    first = sample()
    time.sleep(20)
    require(sample() > first and pipeline() == p, "no heartbeat progress")
    sys.exit(0)
if action == "inspect":
    check_api()
    sys.exit(0)
deadline = time.monotonic() + 2100
first = None
sizes = {}
while time.monotonic() < deadline:
    new = opened(p)
    if new.keys() == old.keys():
        changed = [new[k] != old[k] for k in old]
        if any(changed) and first is None:
            first = time.monotonic()
        for k, path in new.items():
            if path != old[k] and path not in sizes:
                sizes[path] = path.stat().st_size
        if all(changed):
            break
    time.sleep(1)
else:
    raise SystemExit("rotation timeout")
for path in old.values():
    verify_closed(path)
# The recorder on Data8 can buffer approximately 20 s between writes.
# Compare each file with its own first observed size, also during decoding.
growth_deadline = min(deadline, first + 45)
while not all(path.stat().st_size > sizes[path] for path in new.values()):
    require(time.monotonic() < growth_deadline, "a new stream is not growing")
    time.sleep(1)
require(pipeline() == p and opened(p) == new, "pipeline or files changed")
print("three new segments growing", flush=True)
if action == "rotate-stop":
    require(time.monotonic() - first < 45, "rotation too spread out")
    check_api()
    signal.pidfd_send_signal(fd, signal.SIGTERM)
    print("SIGTERM sent only to", p.name)
PY
)
ee_owner() { /usr/bin/python3 -B "$EE_BAK/owner.py" "$1"; }
ee_owner inspect
~~~

`inspect` должен показать PID и три ожидаемые камеры. Не продолжать при посторонних процессах, втором запуске той же конфигурации, нехватке пространства или нездоровой записи. До остановки согласовать действия на случай обрыва SSH.

## 3. Окно остановки

Остановить только таймеры, дождаться выхода ранее начатых проверок. Если какая-либо проверка зависла или идёт рестарт, прервать процедуру и выяснить причину. Не останавливать наугад фоновые единицы с `KillMode=process`. При наличии только штатной нагрузки выполнить адресную остановку. Планировать эту команду к концу 30-минутного сегмента. Функция ждёт ротации до 35 минут. На этом узле рост трёх файлов наблюдался за 20 секунд, поскольку запись идёт порциями. Если за 45 секунд с первой ротации не успели подтвердить рост и декодирование всех трёх потоков, сигнал не посылается.

~~~bash
ee_pause
ee_owner inspect
ee_owner rotate-stop
~~~

Дождаться исчезновения scope и старого CLI. Не ждать завершения по одному лишь `kill -0` или наличию PID в `/proc`. Процесс в состоянии `Z` уже завершился и может оставаться там до обработки статуса родителем. При наличии постороннего scope, живых дочерних процессов, нештатного завершения либо изменения состава группы API не продолжать. Не применять `pkill`, `killall` или остановку всех scope. Если старый launcher остался в состоянии `failed`, проверить его `MainPID`, `ControlGroup` и `Result` и выяснить причину, прежде чем сбрасывать состояние именно этого юнита.

~~~bash
for i in {1..120}; do if ee_free; then break; fi; sleep 1; done
ee_free
ee_owner api
ee_ctl stop evileye.service
[[ $(ee_ctl show evileye.service -p ActiveState --value) == inactive ]]
ee_port_free
ee_quiet
cmp "$STAGE/config.before.json" "$EE_FILE"
~~~

**Пауза для [основной инструкции](../PRODUCTION.ru.md)**. Выполнить переключение кода из проверенного bundle и действия с БД. Сохранить результат проверки целевой ревизии. К этому моменту все процессы, использующие editable-установку, должны завершиться. Не запускать сайт до установки конфигурации и копий скриптов.

## 4. Установить файлы и проверить preview

Функции этого блока нужны и для отката. На каждую замену создаётся временный файл в каталоге назначения. Копирование атрибутов идёт с исходного рабочего файла, проверяются владелец, группа и режим. Каталоги и журнал мониторинга остаются на месте.

~~~bash
ee_replace() {
    local src=$1 dst=$2 ref=$3 tmp part
    for part in "$src" "$dst" "$ref"; do [[ -f $part && ! -L $part ]]; done
    [[ $(stat -c '%h:%U' "$dst") == 1:user ]]
    tmp=$(mktemp "$(dirname "$dst")/.upgrade.XXXXXXXX")
    cp -a -- "$ref" "$tmp"
    cat -- "$src" >"$tmp"
    cmp -- "$src" "$tmp"
    [[ $(stat -c '%u:%g:%a' "$tmp") == "$(stat -c '%u:%g:%a' "$ref")" ]]
    mv -T -- "$tmp" "$dst"
}
ee_install() {
    local mode=$1 f dir
    ee_quiet
    ee_free
    [[ $(ee_ctl show evileye.service -p ActiveState --value) == inactive ]]
    (cd "$EE_BAK" && sha256sum --quiet -c SHA256SUMS)
    for f in "${EE_UNITS[@]}"; do cmp "$EE_BAK/units/$f" "$EE_USER/$f"; done
    case "$mode" in
      preview)
        [[ $(git -C "$EE_REPO" rev-parse HEAD) == "$TARGET" && $TARGET != "$BASE" ]]
        cmp "$STAGE/config.before.json" "$EE_FILE"
        dir=$EE_REPO/evileye/deploy_monitor/scripts
        for f in "${EE_SCRIPTS[@]}"; do
            cmp "$dir/$f" "$EE_REPO/deploy/monitor/scripts/$f"
            cmp "$EE_BAK/scripts/$f" "$EE_MON/scripts/$f"
        done ;;
      rollback)
        [[ $(git -C "$EE_REPO" rev-parse HEAD) == "$BASE" && $BASE == dbea4e70* ]]
        dir=$EE_BAK/scripts ;;
      *) return 1 ;;
    esac
    /usr/bin/python3 -B - "$STAGE/config.$mode.json" "$mode" <<'PY'
import json, sys
s = json.load(open(sys.argv[1]))["storage_monitor"]
if sys.argv[2] == "preview":
    ok = (s["enabled"] is True and s["mode"] == "preview" and s["retention_days"]["streaming_video"] == 30
          and s["min_free_space_percent"] == 10 and s["required_mount"] == "/media/user/Data8")
else:
    ok = s["enabled"] is False
sys.exit(not ok)
PY
    for f in "${EE_SCRIPTS[@]}"; do bash -n "$dir/$f"; done
    for f in "${EE_SCRIPTS[@]}"; do
        ee_replace "$dir/$f" "$EE_MON/scripts/$f" "$EE_BAK/scripts/$f"
    done
    ee_replace "$STAGE/config.$mode.json" "$EE_FILE" "$EE_FILE"
    [[ $(stat -c '%U:%G:%a' "$EE_FILE") == user:user:600 ]]
    ee_check_code
}
~~~

### Однократный запуск API без камер

Для этого узла подходит исходный пользовательский юнит с `Restart=on-failure`, без других drop-in и с проверенной строкой `ExecStart`. Временный файл в `$XDG_RUNTIME_DIR/systemd/user` сбрасывает эту строку и задаёт команду без `--config`. На время загрузки API он запрещает автоматический рестарт. После ответа API обработчик `EXIT` удаляет только файл этого окна и перечитывает юниты без перезапуска службы. Сверяем `InvocationID`, реальные аргументы обоих процессов и неизменность JSON. Содержимое постоянного юнита и параметры следующего запуска остаются прежними.

~~~bash
ee_override_text() {
    local stage
    stage=$(stat -c '%d:%i' "$EE_BAK") || return 1
    printf '%s\n' "# EvilEye upgrade $stage" '[Service]' 'ExecStart=' "ExecStart=$EE_API_CMD" 'Restart=no'
}
ee_restore_api() {
    [[ $(id -un) == user && ${XDG_RUNTIME_DIR:-} == "$EE_RUNTIME" ]] || return 1
    [[ $(realpath -e "$EE_DROP_DIR") == "$EE_DROP_DIR" && $(stat -c '%U:%a' "$EE_DROP_DIR") == user:700 ]] || return 1
    [[ -f $EE_DROP && ! -L $EE_DROP && $(stat -c '%U:%a:%h' "$EE_DROP") == user:600:1 ]] || return 1
    cmp -s -- "$EE_DROP" <(ee_override_text) || return 1
    rm -- "$EE_DROP" || return 1
    rmdir -- "$EE_DROP_DIR" || return 1
    ee_ctl daemon-reload
}
ee_api_only() {
    local mode=$1 id
    id=$(cat "$EE_BAK/api.$mode.id")
    [[ $id =~ ^[[:xdigit:]]{32}$ ]]
    ee_original_api
    cmp "$EE_BAK/units/evileye.service" "$EE_USER/evileye.service"
    ee_api
    ee_owner api-only
    ee_prop ActiveState active
    ee_prop InvocationID "$id"
    cmp "$STAGE/config.$mode.json" "$EE_FILE"
}
ee_start_api() {
    local mode=$1 id loaded
    [[ $mode == preview || $mode == rollback ]]
    ee_quiet
    ee_free
    ee_port_free
    mountpoint -q /media/user/Data8
    [[ -w /media/user/Data8/EvilEyeData ]]
    ee_original_api
    ee_prop ActiveState inactive
    cmp "$EE_BAK/units/evileye.service" "$EE_USER/evileye.service"
    cmp "$STAGE/config.$mode.json" "$EE_FILE"
    [[ ! -e $EE_BAK/api.$mode.id && ! -L $EE_BAK/api.$mode.id ]]
    (
        set -euo pipefail
        umask 077
        mkdir -p -- "$EE_RUNTIME/systemd/user"
        mkdir -m 700 -- "$EE_DROP_DIR"
        trap 'ee_restore_api || { echo "Check runtime drop-in and daemon-reload" >&2; exit 1; }' EXIT
        trap 'exit 130' HUP INT TERM
        (set -C; ee_override_text >"$EE_DROP")
        ee_ctl daemon-reload
        ee_prop DropInPaths "$EE_DROP"
        ee_prop Restart no
        loaded=$(ee_ctl show evileye.service -p ExecStart --value)
        [[ $loaded == *"argv[]=$EE_API_CMD ;"* && $loaded != *--config* ]]
        ee_prop ActiveState inactive
        ee_free
        ee_ctl start evileye.service
        ee_api
        ee_owner api-only
        ee_free
        id=$(ee_ctl show evileye.service -p InvocationID --value)
        [[ $id =~ ^[[:xdigit:]]{32}$ ]]
        (set -C; printf '%s\n' "$id" >"$EE_BAK/api.$mode.id")
    )
    ee_api_only "$mode"
    ee_free
    (cd "$EE_SITE" && /usr/bin/python3 -B -c \
      'from evileye.stack_control import should_use_managed_launch; import sys; sys.exit(not should_use_managed_launch())')
}
~~~

Выполняйте функции как отдельные команды при `set -e`, вне условий, цепочек `&&`, `||` и конвейеров. Если сессия оборвалась, проверьте `ee_ctl show evileye.service -p ActiveState -p MainPID -p InvocationID -p DropInPaths` и наличие `$EE_DROP`. Восстановите переменные и функции из той же копии инструкции. Для оставшегося файла этого окна выполните `ee_restore_api`. Если файл уже убран, а перечитывание прервалось, выполните `ee_ctl daemon-reload`. Сверьте `ee_original_api` и состав группы. При постороннем файле, изменении владельца или отказе проверки остановитесь для разбора. Не применяйте `systemctl revert`, удаление каталога с содержимым или повторный старт.

### Проверка preview

После подтверждения целевой ревизии запустить **только** блок предварительного просмотра. Ответ `/ready` подтверждает доступность API по loopback. Его недостаточно для приёмки обработки. `preflight` проверяет тома, резерв SHM и блокировку ручной остановки. После восстановления юнита любой рестарт API снова может запустить камеры. Непосредственно перед единственным запуском обработчика повторно проверяются экземпляр API и отсутствие обработчика. Диагностика передаётся через окружение этого CLI в отдельный scope. Команда `diagnostics` проверяет две переменные у `process.py` без печати окружения. При отказе разобраться с причиной, не сбрасывать блокировки вручную.

~~~bash
ee_install preview
ee_guard preflight
ee_start_api preview
ee_guard preflight
ee_api_only preview
ee_free
EE_SINCE=$(date +%s)
(cd "$EE_SITE" && EVILEYE_PERF_DIAG=1 EVILEYE_PERF_DIAG_EVERY=25 \
    "$EE_BIN" pipeline start "$EE_CFG" --detach --no-gui)
ee_guard ready "$EE_SINCE"
ee_api_only preview
ee_owner diagnostics
ee_owner inspect
ee_owner verify
~~~

`ready` проверяет два heartbeat одного PID и рост видео, затем ставит период ожидания и сбрасывает backoff. `verify` дополнительно ждёт общей ротации и проверяет каждый из трёх потоков. При таймауте проверить текущее состояние, **не повторять запуск** вслепую. Дождаться первого цикла хранения с учётом `initial_delay_seconds`. Проверить только численные результаты из лога текущего запуска.

~~~bash
EE_LOG=$(ee_guard log)
/usr/bin/python3 -B - "$EE_LOG" "$EE_SINCE" <<'PY'
import ast, sys
from pathlib import Path
p = Path(sys.argv[1])
if not p.is_file() or p.stat().st_mtime < int(sys.argv[2]):
    raise SystemExit("missing current log")
cycle = None
with p.open(errors="replace") as log:
    for line in log:
        if "Storage cycle: " in line:
            cycle = ast.literal_eval(line.split("Storage cycle: ", 1)[1].strip())
if not cycle:
    raise SystemExit("no storage cycle yet")
print({k: cycle.get(k) for k in ("mode","target_days","expired","pressure","selected_bytes",
                                 "deleted","deleted_bytes","errors","degraded")})
if (cycle["checked_at"] < int(sys.argv[2]) or cycle["mode"] != "preview" or cycle["target_days"] != 30 or cycle["deleted"]
        or cycle["deleted_bytes"] or cycle["degraded"]):
    raise SystemExit("review storage status")
PY
~~~

Проверить авторизованным клиентом видимость пяти камер и воспроизведение трёх закрытых сегментов. Сопоставить новый процесс с `monitor/event_heartbeat.json`. Не считать простой сцены признаком отказа. Режим `preview` только подсчитывает кандидатов. При ошибках хранения, отставании очередей, отсутствии кадров или роста файлов не включать автоматические перезапуски.

## 5. Возврат мониторинга после успешной проверки

Таймеры уже включены в автозагрузку. Для `Persistent=true` возможен немедленный запуск пропущенного задания. Запустить блок только при готовности наблюдать первый цикл. После первого запуска дождаться двух пятиминутных проверок watchdog, сверить результат, рост записи, прежний PID и отсутствие повторных стартов. Утренний отчёт до 09:00 может ещё не выполняться.

~~~bash
ee_quiet
ee_api_only preview
ee_owner diagnostics
ee_owner inspect
EE_PID=$(ee_guard child)
[[ $EE_PID =~ ^[0-9]+$ ]]
ee_ctl start "${EE_TIMERS[@]}"
ee_ctl list-timers --all 'evileye-*'
~~~

~~~bash
for u in "${EE_TIMERS[@]}"; do ee_ctl is-active "$u"; done
for u in "${EE_JOBS[@]}"; do
    ee_ctl show "$u" -p Result -p ExecMainStatus -p ExecMainExitTimestamp
done
[[ $(ee_guard child) == "$EE_PID" ]]
ee_api_only preview
ee_owner diagnostics
ee_owner inspect
ee_owner verify
/usr/bin/python3 -B - "$EE_MON/state.json" "$EE_PID" <<'PY'
import json, sys
v = json.load(open(sys.argv[1]))
print({k: v.get(k) for k in ("timestamp", "status", "reason", "child_pid", "recording_expected")})
sys.exit(v.get("child_pid") != int(sys.argv[2]) or v.get("status") != "ok")
PY
~~~

При инциденте выполнить `ee_pause` и исследовать причины до следующего ручного решения. Запуск режима удаления в процедуру не входит.

## 6. Откат

1. Выполнить `ee_pause`. Если конвейер работает, повторить `ee_owner inspect` и `ee_owner rotate-stop` из раздела 3, дождаться `ee_free`. Если запуск уже завершился аварийно, проверить отсутствие процесса, осиротевших работников и scope, пропустить отправку сигнала. Если конвейер жив, но не пишет, ротация не подтверждается. В таком случае необходима отдельная оценка риска незавершённых файлов, не применять принудительное завершение автоматически.
2. Убедиться, что временный drop-in убран по разделу 4. Выполнить `ee_original_api` и `ee_free`. Если API активен, выполнить `ee_owner api` и `ee_ctl stop evileye.service`. Если служба уже остановлена, проверить `ActiveState=inactive` и пустую группу. Отдельно проверить освобождение порта. При запуске камер внутри API или ином расхождении остановить процедуру.
3. Сохранить установленные файлы перед обратной заменой, включая возможные изменения операторов.

~~~bash
ee_quiet
ee_free
ee_prop ActiveState inactive
ee_port_free
EE_FAILED=$(mktemp -d "$EE_BAK/failed.XXXXXXXX")
cp -a -- "$EE_FILE" "$EE_MON/scripts" "$EE_FAILED/"
df -h /media/user/Data8 /dev/shm
df -i /media/user/Data8 /dev/shm
~~~

4. Вернуть код `dbea4e70` и выполнить согласованный этап совместимости БД из [основной инструкции](../PRODUCTION.ru.md). Проверить доступность тома, места, инодов и SHM вручную. В старом пакете нет нового `preflight`. Файл `config.before.json` оставлять в резерве. Для запуска используется **`config.rollback.json` с `storage_monitor.enabled=false`**, поскольку старый код не поддерживает режим `preview`. Старую локальную версию `event_health.sh` вернуть из резервной копии вместе с другими скриптами.

~~~bash
ee_install rollback
ee_start_api rollback
EE_LAUNCH=evileye-upgrade-launch-$(date +%Y%m%d%H%M%S)
ee_api_only rollback
ee_free
systemd-run --user --collect --unit="$EE_LAUNCH" --working-directory="$EE_SITE" \
    --setenv=EVILEYE_PERF_DIAG=1 --setenv=EVILEYE_PERF_DIAG_EVERY=25 \
    "$EE_BIN" pipeline start "$EE_CFG" --detach --no-gui
~~~

5. Дождаться запуска обработчика. В `dbea4e70` временный CLI может оставаться активным до завершения обработки. Для его временной службы обе переменные заданы через `systemd-run --user --setenv`. Не выводить аргументы процессов старой версии и полное окружение, они могут содержать токены. Проверить API, возраст и смену heartbeat, все три закрытые записи и рост новых файлов, авторизованное воспроизведение. Ниже проверка чтения, повторная команда запуска не нужна.

~~~bash
ee_api_only rollback
ee_owner diagnostics
ee_owner inspect
ee_owner heartbeat
ee_owner verify
~~~

6. Убедиться, что проверка heartbeat прошла с тем же PID. Старые скрипты не защищают от прежнего цикла перезапусков и переполнения диска. До стабилизации оставить таймеры остановленными, назначить дежурного, отслеживать свободное место и SHM. Простая остановка таймеров сохраняет автозагрузку при перезагрузке. Возвращать их только отдельным решением после проверки состояния и резервов. Обратная команда для исходного набора включённых таймеров — `ee_ctl start "${EE_TIMERS[@]}"`, затем `ee_ctl list-timers --all 'evileye-*'` и наблюдение первого цикла. Не переносить старые счётчики поверх текущих. Сохранить закрытый каталог окна и зафиксировать фактический интервал пропуска записи.
