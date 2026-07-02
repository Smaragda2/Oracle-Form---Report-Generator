
from __future__ import annotations

import threading
import traceback
from pathlib import Path
import tkinter as tk
from tkinter import ttk, filedialog, messagebox

from generator import generate_report

import sys


def resource_path(relative: str) -> Path:
    base = Path(getattr(sys, '_MEIPASS', Path(__file__).resolve().parent))
    return base / relative



class App(tk.Tk):
    def __init__(self):
        super().__init__()
        self.title("Oracle Forms HTML Reporter")
        self.geometry("860x540")
        self.minsize(860, 540)

        self.xml_path = tk.StringVar()
        self.out_path = tk.StringVar()

        self._build_ui()

    def _build_ui(self):
        frm = ttk.Frame(self, padding=14)
        frm.pack(fill="both", expand=True)

        # Inputs
        row = 0
        ttk.Label(frm, text="Input Forms XML export (.xml):").grid(row=row, column=0, sticky="w")
        ttk.Entry(frm, textvariable=self.xml_path).grid(row=row, column=1, sticky="ew", padx=(10, 6))
        ttk.Button(frm, text="Browse…", command=self.browse_xml).grid(row=row, column=2, sticky="e")
        row += 1

        ttk.Label(frm, text="Output HTML path:").grid(row=row, column=0, sticky="w", pady=(10, 0))
        ttk.Entry(frm, textvariable=self.out_path).grid(row=row, column=1, sticky="ew", padx=(10, 6), pady=(10, 0))
        ttk.Button(frm, text="Save as…", command=self.browse_out).grid(row=row, column=2, sticky="e", pady=(10, 0))
        row += 1


        frm.columnconfigure(1, weight=1)

        # Actions
        row += 1
        btns = ttk.Frame(frm)
        btns.grid(row=row, column=0, columnspan=3, sticky="ew", pady=(14, 8))
        self.btn_generate = ttk.Button(btns, text="Generate report", command=self.on_generate)
        self.btn_generate.pack(side="left")
        self.pb = ttk.Progressbar(btns, mode="indeterminate")
        self.pb.pack(side="left", padx=10, fill="x", expand=True)

        # Log
        row += 1
        ttk.Label(frm, text="Progress:").grid(row=row, column=0, sticky="w", pady=(8, 0))
        row += 1
        self.log = tk.Text(frm, height=18, wrap="word")
        self.log.grid(row=row, column=0, columnspan=3, sticky="nsew")
        frm.rowconfigure(row, weight=1)

        # Tips
        row += 1
        tip = ("Tip: The tool generates a single-file HTML (embedded CSS/JS). "
               "Template and STANDARDS library (XML export) are embedded in the executable.")
        ttk.Label(frm, text=tip, foreground="#555").grid(row=row, column=0, columnspan=3, sticky="w", pady=(10, 0))

    def browse_xml(self):
        p = filedialog.askopenfilename(title="Select Forms XML export", filetypes=[("Forms XML", "*.xml"), ("All files", "*.*")])
        if not p:
            return

        self.xml_path.set(p)

        # Always update the output file name based on the selected XML,
        # but keep the user's chosen output directory (if any).
        suggested_name = str(Path(p).with_suffix(".report.html").name)

        current_out = self.out_path.get().strip()
        if not current_out:
            self.out_path.set(str(Path(p).with_suffix(".report.html")))
            return

        cur_path = Path(current_out)
        out_dir = cur_path.parent if cur_path.parent else Path(".")
        self.out_path.set(str(out_dir / suggested_name))


    def browse_out(self):
        p = filedialog.asksaveasfilename(
            title="Save HTML report as",
            defaultextension=".html",
            filetypes=[("HTML", "*.html"), ("All files", "*.*")]
        )
        if p:
            self.out_path.set(p)

    def log_line(self, msg: str):
        self.log.insert("end", msg + "\n")
        self.log.see("end")
        self.update_idletasks()

    def on_generate(self):
        xml = self.xml_path.get().strip()
        out = self.out_path.get().strip()

        if not xml:
            messagebox.showerror("Missing input", "Please select a Forms XML export file.")
            return
        if not out:
            messagebox.showerror("Missing output", "Please choose where to save the HTML report.")
            return

        xml_p = Path(xml)
        out_p = Path(out)
        template_p = resource_path("template_v8.html")
        standards_p = resource_path("STANDARDS_olb.xml") if resource_path("STANDARDS_olb.xml").exists() else None

        if not xml_p.exists():
            messagebox.showerror("File not found", f"Input file does not exist:\n{xml_p}")
            return
        if not template_p.exists():
            messagebox.showerror("Missing template", f"Missing template file:\n{template_p}")
            return

        self.btn_generate.config(state="disabled")
        self.pb.start(12)
        self.log.delete("1.0", "end")
        self.log_line("Starting…")

        def worker():
            try:
                generate_report(xml_p, out_p, template_p, standards_p, progress=self._threadsafe_log)
                self._threadsafe_done(ok=True, out_path=str(out_p))
            except Exception as e:
                tb = traceback.format_exc()
                self._threadsafe_done(ok=False, err=str(e), tb=tb)

        threading.Thread(target=worker, daemon=True).start()

    def _threadsafe_log(self, msg: str):
        self.after(0, lambda: self.log_line(msg))

    def _threadsafe_done(self, ok: bool, out_path: str = "", err: str = "", tb: str = ""):
        def finalize():
            self.pb.stop()
            self.btn_generate.config(state="normal")
            if ok:
                self.log_line("✅ Finished.")
                messagebox.showinfo("Done", f"Report generated:\n{out_path}")
            else:
                self.log_line("❌ Failed.")
                self.log_line(err)
                self.log_line(tb)
                messagebox.showerror("Error", f"{err}\n\nDetails were printed in the log.")
        self.after(0, finalize)


if __name__ == "__main__":
    App().mainloop()