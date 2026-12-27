"""Expanded Machine view. The dashboard owns sampling and the shared minute of history."""

from tkinter import ttk

import dashboard_ui as ui


def gib(value):
    return "—" if value is None else f"{value / 1024 ** 3:.2f} GiB"


def mib(value):
    return "—" if value is None else f"{value / 1024 ** 2:,.1f} MiB"


class ResourceDetail(ttk.Frame):
    def __init__(self, parent, source, close, switch):
        super().__init__(parent)
        self.source = source
        self.history = ()
        self.is_gpu = isinstance(source, tuple)
        self.default = {"cpu": "All processors", "memory": "RAM in use"}.get(source, "Busiest engine")
        self.resources = {}
        self.switch = switch
        self.columnconfigure(0, weight=1)
        self.rowconfigure(2, weight=3)
        self.rowconfigure(4, weight=2)

        bar = ttk.Frame(self)
        bar.grid(row=0, column=0, sticky="ew", pady=(0, ui.px(10)))
        back = ttk.Button(bar, text="←  All resources", command=close)
        back.pack(side="left")
        self.back = back
        self.resource = ttk.Combobox(bar, state="readonly", width=38)
        self.resource.pack(side="left", padx=ui.px(10))
        self.resource.bind("<<ComboboxSelected>>", lambda _: self.switch(self.resources[self.resource.get()]))
        self.selector = ttk.Combobox(bar, state="readonly", width=34)
        if source != "memory":
            self.selector.pack(side="right")
            self.selector.bind("<<ComboboxSelected>>", lambda _: self.draw())
        self.selector.set(self.default)
        self.error = ttk.Label(self, style="Warn.TLabel", wraplength=ui.px(680))

        chart = ui.Card(self, padding=ui.px(14), border=True)
        chart.grid(row=2, column=0, sticky="nsew")
        self.graph = ui.HistoryGraph(chart, "Memory in use" if source == "memory" else "Utilization",
                                     expanded=True)
        self.graph.pack(fill="both", expand=True)

        summary = ttk.Frame(self)
        summary.grid(row=3, column=0, sticky="ew", pady=ui.px(12))
        self.metrics = []
        for i in range(4):
            summary.columnconfigure(i, weight=1, uniform="summary")
            label = ttk.Label(summary, style="Muted.TLabel")
            label.grid(row=0, column=i, sticky="w")
            value = ttk.Label(summary, font=("Segoe UI Semibold", 12))
            value.grid(row=1, column=i, sticky="w")
            self.metrics.append((label, value))

        title = "GPU memory by process" if self.is_gpu else "Process groups by " + (
            "CPU usage" if source == "cpu" else "RAM in use")
        processes = ui.Card(self, title)
        processes.grid(row=4, column=0, sticky="nsew")
        if self.is_gpu:
            columns = (("#0", "Process", 190, "w"), ("pid", "PID", 80, "e"), ("dedicated", "Dedicated", 125, "e"),
                       ("shared", "Shared", 125, "e"), ("model", "Model or script", 190, "w"))
        else:
            columns = (("#0", "Name", 220, "w"), ("count", "Processes", 105, "e"), ("cpu", "CPU", 90, "e"),
                       ("ram", "In RAM", 135, "e"), ("commit", "Reserved", 135, "e"))
        frame, self.table = ui.scrolled_tree(processes, columns, height=3, stretch=("#0", "model") if self.is_gpu else None)
        frame.pack(fill="both", expand=True)

    def show_sample(self, sample):
        self.resources = {"CPU": "cpu", "Memory": "memory"}
        for i, gpu in enumerate(sample["gpus"]):
            self.resources[f"GPU {i}  ·  {gpu['name']}"] = gpu["luid"]
        self.resource.configure(values=list(self.resources))
        self.resource.set(next(name for name, key in self.resources.items() if key == self.source))
        if self.is_gpu:
            adapter = next(gpu for gpu in sample["gpus"] if gpu["luid"] == self.source)
            usage = adapter.get("usage") or {}
            stats = [("Dedicated in use", gib(usage.get("Dedicated Usage"))),
                     ("Dedicated capacity", gib(adapter["dedicated_max"])),
                     ("Shared in use", gib(usage.get("Shared Usage"))),
                     ("Shared capacity", gib(adapter["shared_max"]))]
            rows = [(user["name"], user["pid"], mib(user["dedicated"]), mib(user["shared"]), user["label"])
                    for user in adapter["users"]]
        else:
            groups = sample.get("process_groups", [])
            if self.source == "cpu":
                stats = [("Logical processors", sample["logical_cpus"]),
                         ("Processes", sum(group[1] for group in groups) if groups else "—"),
                         ("Mean · last minute", "—"), ("Peak · last minute", "—")]
                order = 2
            else:
                system = sample["system"]
                stats = [("In use", gib(sample["total_ram"] - sample["available_ram"])),
                         ("Available", gib(sample["available_ram"])),
                         ("Committed", gib(system.get("committed"))), ("Commit limit", gib(system.get("commit_limit")))]
                order = 3
            rows = [(name, count, "—" if cpu is None else f"{cpu:.1f}%", mib(ram), mib(commit))
                    for name, count, cpu, ram, commit in sorted(groups, key=lambda row: row[order] or 0, reverse=True)]
        for (label, value), (caption, number) in zip(self.metrics, stats):
            label.configure(text=caption)
            value.configure(text=number)
        previous = self.table.yview()[0]
        selected = self.table.selection()
        self.table.delete(*self.table.get_children())
        for row in rows:
            identity = str(row[1]) if self.is_gpu else row[0]
            self.table.insert("", "end", iid=identity, text=row[0], values=row[1:])
        if selected and self.table.exists(selected[0]):
            self.table.selection_set(selected[0])
        self.table.yview_moveto(previous)

    def show_history(self, history, error):
        self.history = history
        if error and (self.is_gpu or not error.startswith("GPU")):
            self.error.configure(text=error)
            self.error.grid(row=1, column=0, sticky="ew")
        else:
            self.error.grid_remove()
        names = dict.fromkeys(key[1] for _, values in history for key in values
                              if isinstance(key, tuple) and key[0] == self.source)
        options = (self.default, *names)
        if tuple(self.selector.cget("values")) != options:
            self.selector.configure(values=options)
            if self.selector.get() not in options:
                self.selector.set(self.default)
        self.draw()

    def draw(self):
        selection = self.selector.get()
        key = self.source if selection == self.default else (self.source, selection)
        self.graph.update_history(self.history, key)
        if self.source == "cpu":
            values = [value for _, value in self.graph.points if value is not None]
            self.metrics[2][1].configure(text=f"{sum(values) / len(values):.1f}%" if values else "—")
            self.metrics[3][1].configure(text=f"{max(values):.1f}%" if values else "—")
