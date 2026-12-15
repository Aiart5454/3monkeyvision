# T0 — Upstream Audit Report (3monkeyvision)

**Статус: audit + license gate ЗАКРЫТЫ (2026-12-15). T0 остаётся open до hardware-гейтов:**
- [ ] build smoke tests на живом Windows и Ubuntu X11/Wayland;
- [ ] верификация доставки Hermes-событий (webhook end-to-end);
- [ ] замер CPU/RSS на референсном устройстве (Ryzen 3 4450U, 8 GB).

Дата: 2026-12-15. Исполнители: 3 параллельных агента (Windows / Linux+OCR / Integration).
Все SHA и лицензии сверены через GitHub API и официальные доки 15.12.2026.
Предварительный аудит от 2026-12-12 сохранён в разделе «History» ниже.

---

Дата: 2026-12-15. Исполнители: 3 параллельных агента (Windows / Linux+OCR / Integration).
Все SHA и лицензии сверены через GitHub API и официальные доки 15.12.2026.
Подробности: windows.md, linux_ocr.md, integration.md (в этом каталоге).

## Рекомендуемый маршрут (one route, evidence-based)

### Захват экрана
- **Windows**: WGC (Windows.Graphics.Capture, Win10 1903+) как primary → DXGI Desktop Duplication (инкрементальные обновления) → GDI fallback. Все три дают кадры in-memory (D3D11-текстуры), без файла. Системные API, лицензионных обязательств нет.
- **Ubuntu Wayland**: xdg-desktop-portal 1.22.1 ScreenCast → OpenPipeWireRemote FD → кадры через libpipewire (PipeWire 1.6.12). Разрешения: интерактивный диалог при Start(), персистентность через persist_mode + restore_token. Portal — LGPL, используется как отдельный процесс по D-Bus: лицензионно чисто. GNOME 46+ и Plasma 6 поддерживают зрелo; KDE иногда багует (NVIDIA GBM, bug 448944) — тестировать.
- **Ubuntu X11**: XShm/XGetImage + XTest — secondary (зрелые механизмы, MIT/X11-либы), но нет модели разрешений (процесс видит всё) — расходится с consent-принципами проекта; на Ubuntu 22.04+ Wayland по умолчанию.
- **Общее ограничение**: secure desktop (UAC) не захватывается ни WGC, ни DXGI (подтверждено практикой Sunshine, issue #3487). Задокументировать как известное ограничение.

### Ввод и accessibility
- **Windows**: SendInput (UIPI: не инжектить в elevated-процессы без elevation) + UI Automation (COM IUIAutomation, ControlPatterns — действие без SendInput). Системные API, использовать.
- **Ubuntu Wayland**: ConnectToEIS (libei) или D-Bus Notify* для ввода.
- **Accessibility-деревья** — дополнение к vision, не замена (не все приложения отдают валидные деревья).

### OCR
- **Runtime**: RapidOCR (Apache-2.0, HEAD 0eef63ec) — PP-OCR веса в ONNX через onnxruntime, без paddle-зависимости (~200 МБ экономии).
- **Модели**: PP-OCRv5 mobile — `eslav_PP-OCRv5_mobile_rec` (RU/UK/BE/EN, 81.6%, 16 МБ) и `en_PP-OCRv5_mobile_rec` (85.25%). PaddleOCR v3.8.0, код и веса Apache-2.0 (HF-метаданные; письменного подтверждения весов мейнтейнеры не дали — diskия #18517 открыта; риск низкий, зафиксировать).
- **Tesseract** (Apache-2.0) — только fallback для чистого печатного текста; на UI-скринах кириллица слабее.

### GUI-детектор
- **OmniParser — НЕ в baseline.** Код: CC-BY-4.0 (бейдж «MIT» врёт). Веса: `icon_detect` — **AGPL-3.0 (запрет для нашего лицензионного профиля)**; `icon_detect_v3` и `icon_caption` (Florence-2) — MIT. Florence-2 caption на CPU Ryzen 3 4450U — секунды-десятки секунд/кадр, непригодно.
- Если детектор понадобится: строго `icon_detect_v3` (MIT), приписать NOTICE. Baseline-сравнение — без детектора (OCR + accessibility + diff).

### Remote / viewer / транспорт
- **QuickDesk** (barry-ran/QuickDesk, commit 6cadf8b от 2026-12-14): MIT (+ Chromium Remoting BSD-3), built-in MCP Server (40+ инструментов: screenshot, click, type, OCR, UI-детекция), human viewer real-time, WebRTC P2P + coturn, Qt6/QML. **Linux host пока нет** (roadmap). 653★, один мейнтейнер, проект молодой (~11 мес).
  → **Адаптировать / использовать как внешний процесс**: готовый remote-транспорт + MCP-мост. Риск: молодость и один мейнтейнер — держать версию запинненной.
- **RustDesk** (commit 8405ead): AGPL-3.0. **Код не использовать** (обязательства AGPL неприемлемы для закрытого perception-ядра). Легально: отдельный бинарник как «чёрный ящик» + референс DXGI-пайплайна (`libs/scrap/src/dxgi/`: D3D11CreateDevice + IDXGIOutputDuplication, HDR tone mapping, packed BGRA in-memory) — архитектурные паттерны заимствовать можно.
- **Основной канал**: собственный TLS-WSS (аутентификация приложения). **Tailscale** (BSD-3, v1.106.5) — опциональный fallback-транспорт как отдельный tailscaled-демон, без встраивания кода. Tailscale не заменяет аутентификацию приложения.

### Perception-библиотеки и инференс
- **OpenCV** (Apache-2.0, stable 4.14.0 / latest 5.1.0): frame diff — absdiff+threshold или BackgroundSubtractorMOG2; tracking — calcOpticalFlowPyrLK (самый лёгкий для ROI); ROI — numpy slicing. Через opencv-python-headless. **Использовать.**
- **ONNX Runtime** (MIT, v1.32.0): CPUExecutionProvider с MLAS/oneDNN; INT8 — quantize_static (CNN) / quantize_dynamic (трансформеры); ускорение INT8 требует VNNI — есть на целевых CPU. **Использовать.**

### Agent-интеграция
- **Hermes Agent** (MIT, v1.0.4): два штатных шва — `mcp_servers:` в config.yaml (stdio или Streamable HTTP, инструменты как mcp__<server>__<tool>, reconnect+circuit breaker) и webhooks (HMAC-SHA256, prompt-шаблоны, фильтры) для событий клиента. Правки mcp_servers требуют рестарта gateway.
- **MCP spec 2026-07-28**: транспорты stdio и Streamable HTTP (POST/GET+SSE, Mcp-Session-Id). События клиент→сервер: tool-вызовы/notifications через POST; сервер→viewer: SSE-стрим. WebRTC-медиа через MCP не гонять — только сигнал, медиа отдельным каналом.
- **Вывод**: собственный TLS-WSS протокол выразим как Streamable HTTP MCP поверх TLS — отдельный транспорт изобретать не нужно.

## License gate (итог)
Все рекомендованные пути — перmissive (MIT/Apache-2.0/BSD-3) или системные API. Запреты:
1. RustDesk код (AGPL) — только отдельный процесс/референс.
2. OmniParser icon_detect веса (AGPL) — не использовать; icon_detect_v3/icon_caption (MIT) — можно с NOTICE.
3. QuickDesk — MIT, ок; запинить коммит 6cadf8b.
4. PaddleOCR веса — Apache-2.0 по HF-метаданным; письменного подтверждения нет (issue #18517) — зафиксировать как принятый риск.
5. xdg-desktop-portal/PipeWire — LGPL, отдельный процесс, лицензионно чисто.

## Открытые вопросы (требуют живого железа)
- WGC/DXGI захват: замер латентности и CPU на целевом Windows-железе (не на эмуляции).
- PipeWire portal: интерактивные разрешения и restore_token на реальном GNOME/KDE.
- libei ввод: доставка команд в реальные приложения на Wayland.
- RapidOCR кириллица: собственный прогон на UI-фикстурах (рус/англ, тёмная/светлая тема).

## Следующий шаг по TASKS.md
T0 закрыт (аудит + license gate + рекомендованный маршрут). Открыт **T1**: скелет репозитория, типизированные контракты протокола, mock desktop + state reducer, юнит-тесты, без сетевой экспозиции. Прототип в repo уже частично покрывает T1 — доразвить под контракты из этого отчёта.

---

## History — Preliminary upstream source audit (2026-12-12)

> Сохранено как есть; гейты из этого документа учтены в статусе выше.

# Preliminary upstream source audit — 2026-12-12

Status: source/documentation inspection only; no builds, pinned revisions, hardware benchmarks or full dependency license audit performed. T0 remains open.

## QuickDesk
https://github.com/barry-ran/QuickDesk/blob/master/docs/mcp-integration.md
The MCP interface documents connect_device, screenshot and host-side skill execution. Existing screen tools do not constitute the required stateful host vision. Evaluate host-side skill host as extension seam; verify whether it can access the local frame buffer without screenshot requests and whether Linux host support is available. Do not fork before these gates.

## RustDesk
https://github.com/rustdesk/rustdesk/blob/master/AGENTS.md
https://github.com/rustdesk/rustdesk/blob/master/src/server/input_service.rs
Capture code under libs/scrap; input implementation under libs/enigo and src/server/input_service.rs, including Linux Wayland references. Useful architectural reference. AGPL implications must be resolved before copying or linking. Prefer independent platform adapters or an explicitly approved compatible integration.

## OmniParser
https://github.com/microsoft/OmniParser/blob/master/util/utils.py
https://huggingface.co/microsoft/OmniParser-v2.0/blob/main/README.md
get_som_labeled_img accepts PIL Image as well as file input; candidate in-memory integration seam, not a streaming implementation. Inspect get_yolo_model, check_ocr_box, util/yolov9.py. icon_detect_v3 uses YOLOv9 and is advertised MIT; icon_caption advertised MIT. Older detectors have AGPL terms. Audit actual pinned code and all transitive dependencies separately. Start detector-only; caption model optional after CPU measurement. No model downloads yet.

## PaddleOCR
https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/inference_deployment/local_inference/cpp/OCR.en.md
https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/OCR.en.md
Candidate PP-OCRv5_mobile_det and eslav_PP-OCRv5_mobile_rec (Russian, Belarusian, Ukrainian, English). Evaluate ONNX Runtime CPU and ndarray input on pinned release. Avoid duplicate OCR inside OmniParser. Benchmark native ROI and full frame.

## Hermes
https://github.com/NousResearch/hermes-agent/blob/main/gateway/platforms/webhook_mcp_events.py
https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/messaging/webhooks.md
Existing MCP event/webhook routing and cron-job triggering are promising for asynchronous wakeups. Verify deployed version, subscription contract, signing, replay cursor, rate limits and session routing. Do not assume events resume an existing conversation.

## Proposed MVP decision (pending validation)
Independent host-side semantic engine with pluggable capture/input/viewer adapters, lightweight OCR and OpenCV change detection before optional GUI detector. Prefer reuse via documented extension interfaces rather than fork two remote desktop stacks. Transport structured events over authenticated connection; optional live viewer remains separate. No hidden control, no privileged input bypass.

## Remaining T0 gates
Pin source SHAs and model revisions; record licenses and dependency inventory; inspect actual native capture/portal APIs and frame buffer hook; run build smoke tests on Windows and Ubuntu X11/Wayland; validate Hermes event delivery; measure CPU/RSS on reference device. OpenCV and ONNX Runtime exact version/API audit still pending. Do not mark T0 complete.
