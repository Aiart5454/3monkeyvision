# Upstream evaluation (not completed)

Do not assume these projects implement all needed interfaces; inspect actual code, README, releases, platform support, license at pinned commit and model weight terms. Record links to specific files and reproduction steps. No upstream code has been imported yet.

| Candidate | Evaluation purpose |
| --- | --- |
| https://github.com/barry-ran/QuickDesk | Remote desktop / MCP / viewer; check Linux host support and local frame hooks |
| https://github.com/rustdesk/rustdesk | Cross-platform remote desktop baseline; AGPL obligations must be resolved before reuse |
| https://github.com/microsoft/OmniParser | UI detector and optional icon semantic description; audit each weight license |
| https://github.com/PaddlePaddle/PaddleOCR | Lightweight local OCR, Russian and English model availability |
| https://github.com/opencv/opencv | Change detection, tracking, ROI |
| https://github.com/microsoft/onnxruntime | CPU inference, quantization and supported execution providers |
| https://github.com/tailscale/tailscale | Optional encrypted network transport |
| https://github.com/NousResearch/hermes-agent | MCP registration and supported event/task integration |

Additional official references: https://flatpak.github.io/xdg-desktop-portal/ ; https://learn.microsoft.com/en-us/windows/uwp/audio-video-camera/screen-capture ; https://modelcontextprotocol.io/ .

Task 0 output: comparison of existing host/viewer solutions vs thin native capture adapters, integration seams, reproducible build smoke tests, license inventory and recommended route. Prefer extension/composition over maintaining two large forks. No license declared for project until owner approves after audit. Never infer redistribution rights from repository license alone.
