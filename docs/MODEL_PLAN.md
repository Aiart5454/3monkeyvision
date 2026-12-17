# MODEL_PLAN — какие модели и когда обучение

Статус: 2026-12-15. Corpus-пайплайн проверен (smoke 20/20), обучение ждёт GPU.

## Стек (три слоя)

1. **OCR / текст** — RapidOCR PP-OCRv5 mobile + ESLAV (Apache-2.0).
   Готов в T4, off-the-shelf, **без обучения**. Кириллица проверена на
   EVO-X2 и эталонном ноутбуке (Win11).
2. **Детектор (интерактивные области / иконки)** — OmniParser v2
   `icon_detect_v3` (база YOLOv9-E, веса **MIT**, перепубликованы
   microsoft 2026/07). Старый `icon_detect` (YOLOv8/Ultralytics) —
   AGPL-3.0, **не берём**; v3 снимает лицензионный блокер T0-аудита.
3. **Понимание / grounding — объект обучения** — **Florence-2 base**
   (270M параметров, MIT). Это именно captioner OmniParser v2.
   Дообучение под GUI grounding: instruction → bounding box элемента.

Обоснование: VISION.md уже планировал «OmniParser detector separate from
caption model, ONNX export after accuracy tests»; Florence-2 — модель из
запроса владельца на GUI-корпус. 270M → LoRA влезает в 12–24 ГБ VRAM,
ONNX/CPU-экспорт для event-driven инференса на эталонном ноутбуке.

## Корпус (проверено 2026-12-15)

- **GroundUI-18k** (HF `Voxel51/GroundUI-18k`): 18 026 samples
  «instruction → нормализованный bbox», web+mobile, английский, 5.2 ГБ.
  Лицензия на карточке НЕ указана → research-grade; проверить прежде
  чем коммерческое развёртывание.
  Даунлоадер: `experiments/model/fetch_corpus.py` (stdlib only).
  Smoke-прогон 20/20 OK: картинки 1280x720, `manifest.jsonl` с
  instruction/bbox/platform.
- **Rico** (HF `Voxel51/rico`): 66 262 UI-скриншота + view hierarchies,
  8.3 ГБ, то же предупреждение по лицензии. Вторая волна.
- **Свои кадры**: позже, разметка реальных WhatsApp/Windows-кадров.
  Приватные скриншоты владельца на сторонний GPU — только с его
  разрешения (правило).

## Протокол обучения (правила владельца)

1. **Baseline off-the-shelf**: оценить OmniParser v2 + Florence-2 как есть
   на своих кадрах (CPU, бесплатно) — метрики до трат.
2. **Smoke**: LoRA, 30 шагов, арендованный GPU — проверить рецепт
  end-to-end, сразу вытянуть артефакты.
3. **Полный прогон**: LoRA rank 16–64, ~2–4 ч на RTX 4090/3090 24 ГБ
   (QLoRA допустим на 12 ГБ). Бюджет $1–5. Дорогая карта не нужна —
   модель 270M.
4. `/workspace` на vast.ai **не персистентен**: adapter + manifest
   забирать до stop/recycle.
5. **Оценка**: grounding IoU на hold-out + своих размеченных кадрах
   против baseline. ONNX-экспорт только после проверки точности
   (правило VISION). Интеграция как optional detector в T4-пайплайн
   (TASKS T4: «optional detectors after baseline»).

## GPU-доступ (блокер)

- EVO-X2: только iGPU Strix Halo (VISION: ROCm не предполагаем).
  Эталонный ноут: GPU нет. xeon/kvm: SSH-доступа нет.
- vast.ai: аккаунт владельца заблокирован для API 2FA (оба ключа
  отклонены, проверено 09.12). Обход — один браузерный вход на хосте
  владельца (адрес не публикуем), далее session-cookie для API.
  **Нужно одно действие владельца.**
- Альтернатива: другой провайдер с разрешения владельца.

## Порядок работ

- [x] Corpus-даунлоадер + smoke-верификация (этот коммит)
- [ ] Полный GroundUI-18k (5.2 ГБ; свободно 495 ГБ)
- [ ] Baseline off-the-shelf на своих кадрах (CPU)
- [ ] GPU smoke (30 шагов) → полный LoRA-прогон
- [ ] Оценка → ONNX → интеграция в perception