"""Local, opt-in live desktop diagnostic. No remote access or recording."""
import time
import tkinter as tk
from tkinter import ttk
import cv2
import mss
import numpy as np
from PIL import Image, ImageTk

class Viewer:
    def __init__(self, root):
        self.root = root
        root.title("3monkey_vision | Local viewer")
        self.capture = None
        self.previous = None
        self.after_id = None
        self.last = None
        self.display = tk.StringVar(value="1")
        bar = ttk.Frame(root)
        bar.pack(fill="x")
        ttk.Label(bar, text="Display number:").pack(side="left")
        ttk.Entry(bar, textvariable=self.display, width=5).pack(side="left")
        ttk.Button(bar, text="Start local capture", command=self.start).pack(side="left")
        ttk.Button(bar, text="Stop", command=self.stop).pack(side="left")
        self.status = ttk.Label(root, text="Stopped. Select a display and press Start.")
        self.status.pack(fill="x")
        self.image = ttk.Label(root)
        self.image.pack()
        root.protocol("WM_DELETE_WINDOW", self.close)

    def start(self):
        self.stop()
        try:
            self.capture = mss.mss()
            index = int(self.display.get())
            if not 1 <= index < len(self.capture.monitors):
                raise ValueError(f"Choose display 1–{len(self.capture.monitors)-1}")
            self.monitor = self.capture.monitors[index]
            self.tick()
        except Exception as exc:
            self.stop()
            self.status.config(text=f"Capture unavailable: {exc}")

    def tick(self):
        self.after_id = None
        if self.capture is None:
            return
        try:
            frame = np.array(self.capture.grab(self.monitor))
            h, w = frame.shape[:2]
            scale = min(1.0, 960 / w, 600 / h)
            frame = cv2.resize(frame, (max(1, int(w*scale)), max(1, int(h*scale))))
            gray = cv2.cvtColor(frame, cv2.COLOR_BGRA2GRAY)
            changed = 0.0
            if self.previous is not None and self.previous.shape == gray.shape:
                changed = float(np.mean(cv2.absdiff(gray, self.previous) > 20)) * 100
            self.previous = gray
            now = time.monotonic()
            fps = 1/(now-self.last) if self.last is not None and now>self.last else 0
            self.last = now
            rgb = cv2.cvtColor(frame, cv2.COLOR_BGRA2RGB)
            self.photo = ImageTk.PhotoImage(Image.fromarray(rgb))
            self.image.configure(image=self.photo)
            self.status.config(text=f"LOCAL CAPTURE ACTIVE | {w}x{h} | {fps:.1f} fps | changed pixels {changed:.1f}%")
            self.after_id = self.root.after(66, self.tick)
        except Exception as exc:
            self.stop()
            self.status.config(text=f"Capture stopped: {exc}")

    def stop(self):
        if self.after_id is not None:
            self.root.after_cancel(self.after_id)
            self.after_id = None
        if self.capture is not None:
            self.capture.close()
            self.capture = None
        self.previous = None
        self.last = None
        self.image.configure(image="")
        self.photo = None
        self.status.config(text="Stopped")

    def close(self):
        self.stop()
        self.root.destroy()

if __name__ == "__main__":
    root = tk.Tk()
    Viewer(root)
    root.mainloop()
