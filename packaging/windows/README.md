# Windows packaging recipe (P1-3) — NOT YET BUILT

Правило спеки: **EXE не обещать до фактической сборки на Windows.**
PyInstaller не кросс-собирается: exe делается только на Windows-хосте
(Python 3.12 x64), deb — только на Linux. Этот каталог — готовый рецепт,
а не артефакт.

## Состав

- `host.spec` — PyInstaller onedir (не onefile: холодный старт и антивирусы),
  entry = `python -m threemonkey.app`, только headless-зависимости.
- `build-exe.ps1` — чистый venv → pip install → pyinstaller → dist/.
- `windows.iss` — Inno Setup, user-level (без админки), RU/EN.

## Сборка (на Windows-машине)

```powershell
py -3.12 -m venv .venv-build
.\.venv-build\Scripts\pip install -e ".[app,perception]" pyinstaller
.\.venv-build\Scripts\pyinstaller packaging\windows\host.spec
iscc packaging\windows\windows.iss   # → dist\3monkey_vision-win-x64-setup.exe
```

## Лицензии весов (спека §252)

В инсталлятор НЕ кладём веса моделей с неподтверждённым правом
распространения. OCR-пайплайн (RapidOCR/onnxruntime) ставится отдельным
шагом `pip install ".[perception]"` из venv, а не бандлится в exe.
Модель pointer-lane (Florence-2) — вообще вне установщика.

## Статус

- [ ] собрать exe на Windows-хосте (нужен ноутбук/VM, не кросс-сборка)
- [ ] собрать setup.exe (Inno Setup)
- [ ] SHA256 + подпись (подпись — отдельное решение владельца)
- [ ] clean-install тест на чистой Windows-VM