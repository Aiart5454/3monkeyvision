# IMPLEMENTATION_STATUS

Живой статус по MASTER_SPEC_v2 (раздел 12). Формат: задача → commit →
команда теста → фактический результат → блокер → следующий шаг.
Готовность не отмечается по существованию файла.

Обновлено: 2026-12-17 (baseline-аудит)

## Baseline (P0-0)

- HEAD: 02f85f6 (main), рабочее дерево чистое до правок P0-0.
- Тесты: `python3 -m unittest discover -s tests` → Ran 114, OK (skipped=10).
- `python3 -m unittest prototype.test_core -v` → Ran 7, OK.
- Licenses: LICENSE у проекта нет (известный блокер раздела 13 Release);
  AGPL-веса icon_detect (YOLOv8) запрещены, icon_detect_v3 (MIT) — опционально.
- Чувствительные данные: найден VNC-адрес владельца в docs/MODEL_PLAN.md —
  удалён из файла в коммите P0-0. Очистка git-истории и ротация — на
  решение владельца (согласование обязательено по спеке).

## Задачи P0

| ID | Статус | Commit | Тест/команда | Результат | Блокер | Следующий шаг |
|----|--------|--------|--------------|-----------|--------|---------------|
| P0-0 | done | 82c7ad2 | unittest discover | 114 OK, skip=10 (system python без cv2; после .venv — 127 OK, skip=1) | — | решение владельца по истории git |
| P0-1 | done | 0ba9f84, caa54ab | tests/test_scene.py + test_workers.py + discover | 135 OK, skip=1 (OCR gate) | — | P0-2: host runtime (viewer/capture+perception+state+mock motor) |
| P0-2 | done | e8c7959 | tests/test_policy.py + test_runtime.py + discover | 23 новых теста OK; suite 158 OK, skip=1; stop latency < 200 ms target на mock; live StateSnapshot+события из кадров; async-OCR лейблы доходят; stale/paused/no-lease цели не исполняются | — | P0-5: TLS-WSS транспорт (P0-3 e2e ждёт GUI-сессию ноутбука) |
| P0-3 | todo | — | реальный verified click/type/drag на Windows | e2e на ноутбуке: задача 3mv_e2e result=1 (bat-имя), чинится | GUI-сессия ноутбука | перезапуск e2e после исправления |
| P0-4 | todo | — | X11 adapter, затем Wayland portal | X11 e2e 9/9 PASS (адаптеры); portal не трогался | Wayland-сессия | Wayland portal smoke |
| P0-5 | todo | — | transport/pairing/policy | — | — | после P0-2 |
| P0-6 | todo | — | MCP bridge + E2E с текстовым агентом | — | — | после P0-5 |

## Факты окружения

- Dev-venv (Linux, headless): `.venv` на Python 3.14; пины (17.12.2026):
  numpy 2.5.5, opencv-python-headless 5.1.0.95, msgpack 1.2.4,
  pillow 13.0.0, websockets 17.4. Прогон: `.venv/bin/python -m unittest discover -s tests`
  → 127 tests, OK (skipped=1: OCR-интеграционный гейт T4_OCR_INTEGRATION=1).
  System python3 без cv2 — perception-тесты раньше молча skip'ились;
  теперь гонять только из .venv.
- Ноутбук-эталон: Ryzen 3 PRO 4450U, 8 GB DDR4, Win11 Pro; доступ по SSH
  (адрес в локальной конфигурации, не в репо). Python 3.12.10, mss 10.2.0.
- SSH-сессия без интерактивной window station: RegisterHotKey/GUI-хуки
  падают с ошибкой 1459 — e2e hotkey требует пользовательской сессии.
  На 17.12.2026 ~13:20 на ноутбуке никто не залогинен интерактивно (quser
  пуст) — реальный e2e P0-3 заблокирован до входа пользователя.
- Локальная машина разработки: EVO-X2, headless; X11 e2e на :99.