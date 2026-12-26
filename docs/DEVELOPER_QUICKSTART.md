# Первый локальный запуск

Этот маршрут использует чистый клон, Python 3.12 и локальный MP4. Для
проверок не нужны рабочие камеры, сервис ОС или PostgreSQL.

## Установка

В корне репозитория создайте окружение `python -m venv .venv`. В Linux
активируйте его командой `source .venv/bin/activate`, в Windows PowerShell
используйте `.\.venv\Scripts\Activate.ps1`. Если версия Python выбирается
через Windows Launcher, создайте окружение командой `py -3.12 -m venv .venv`.

```sh
python -m pip install --upgrade pip
python -m pip install -e ".[dev]"
evileye --help
evileye web check
```

Для CPU в Linux можно заранее установить PyTorch командой
`python -m pip install torch torchvision --index-url https://download.pytorch.org/whl/cpu`.
Список системных библиотек Qt и OpenCV для Ubuntu приведён в задании
`unit` файла `.github/workflows/ci.yml`. Проверка Web выводит состояние
компонентов. Для пересборки интерфейса используйте Node.js 20 и
`evileye web build --force`.

## Локальный файл

Для быстрой автономной проверки запустите
`python -m pytest -q tests/integration/capture/test_developer_video_smoke.py`.
Тест создаёт короткий ролик из 45 кадров во временном каталоге, запускает
процесс захвата и проверяет штатное завершение.

Создайте новый пустой каталог `local-site` в корне клона. Внутри него
создайте `configs` и `videos`. Скопируйте свой короткий ролик в
`local-site/videos/planes_sample.mp4`, а образец
`evileye/samples_configs/pipeline_capture.json` в
`local-site/configs/pipeline_capture.json`. Проверьте в копии
`pipeline.sources[0].camera` и задайте `storage_monitor.enabled` равным
`false`. У образца отключены запись и база данных. Запустите из корня клона

```sh
cd local-site
evileye-process --config configs/pipeline_capture.json --no-gui --autoclose
cd ..
```

Проверьте, что процесс открыл файл и завершился после последнего кадра.
С ключом `--gui` можно увидеть воспроизведение. Чтобы отдельно проверить
Web, из `local-site` выполните `evileye deploy`, затем
`evileye server --host 127.0.0.1 --port 8181 --no-reload`.
Для [первого входа](WEB_UI_GUIDE.md#first-login-and-recovery) используется
файл `web_admin_bootstrap_password.txt`. Сохраните локальные данные вне Git.

## Событие и собственный плагин

Из корня репозитория выполните

```sh
python -m pytest -q tests/unit/events_detectors/test_zone_state_machine.py
python -m pip install -e examples/plugin_package
cd examples/plugin_package
python smoke_pipeline.py
cd ../..
```

Тест зоны формирует синтетическую траекторию, проверяет вход, выход и
повторный визит. Для знакомства с кодом начните с `obj()` в тесте и
перейдите к `evileye/events_detectors/zone_events_detector.py`.
Плагин регистрируется через `evileye.plugins` в `examples/plugin_package/pyproject.toml`.
Успешная проверка выводит маркер `external-package` и проверяет оба режима
обработки, в потоке и в процессе.

## Проверки перед изменением

Запускайте `python tests/run_all_tests.py --type unit --category capture`
для конкретного каталога или `python -m pytest tests/unit -p no:cacheprovider -n auto -q`
для всех модульных тестов. При наличии GNU Make эквивалентные команды
установки и полного прогона называются `make install-dev` и `make test`.
`make lint` выполняет `python scripts/check_undefined_names.py` и
`python scripts/check_mypy_ratchet.py`. `make docs` собирает HTML в `build/docs`.
Интеграционные тесты запускайте только с изолированными тестовыми данными.
