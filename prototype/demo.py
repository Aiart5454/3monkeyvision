"""Run from repository root: python -m prototype.demo"""
import json
from .core import Desktop, Element

def main():
    desktop = Desktop()
    desktop.authorize_mock()
    desktop.update([Element("error", "text", "Connection timed out", (10, 10, 250, 30)),
                    Element("retry", "button", "Retry", (10, 60, 100, 30))])
    state = desktop.observe()
    print("INITIAL STATE", json.dumps(state, ensure_ascii=False))
    result = desktop.click("demo-1", "retry", state["revision"])
    print("COMMAND RESULT", json.dumps(result, ensure_ascii=False))
    print("EVENTS", json.dumps(desktop.since(0), ensure_ascii=False, indent=2))
    print("FINAL STATE", json.dumps(desktop.observe(), ensure_ascii=False))
    desktop.stop()

if __name__ == "__main__":
    main()
