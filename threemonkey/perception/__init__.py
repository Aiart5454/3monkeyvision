"""T4 — vision pipeline: change detection, stable scene IDs, OCR, delta events.

Heavy deps (numpy/cv2) are imported by the submodules, not here, so the core
package stays importable without them. Tests skip cleanly when deps are absent.
"""