import sys
import tkinter as tk
import tkinter.font as fonts
from tkinter import ttk

from .ui_style import INK, LINE, MUTED, PAPER, PRIMARY, SELECT, TONES, Tooltip, ellipsis


class InboxList(ttk.Frame):
    """A multiline inbox with stable mail IDs and a single keyboard selection."""

    def __init__(self, parent, select):
        super().__init__(parent)
        self.items, self.ids = [], {}
        self.selected = None
        self.on_select = select
        self.canvas = tk.Canvas(self, width=260, highlightthickness=1,
                                highlightbackground=LINE, highlightcolor=PRIMARY, background=PAPER)
        self.scroll = ttk.Scrollbar(self, command=self.canvas.yview)
        self.canvas.configure(yscrollcommand=self.scroll.set)
        self.scroll.pack(side='right', fill='y')
        self.canvas.pack(fill='both', expand=True)
        self.title = fonts.Font(self, font='TkDefaultFont')
        self.title.configure(weight='bold')
        self.small = fonts.Font(self, font='TkDefaultFont')
        self.small.configure(size=10)
        self.line = self.title.metrics('linespace')
        self.height = max(73, self.line * 3 + 22)
        self.canvas.bind('<Configure>', lambda _: self.draw())
        self.canvas.bind('<Button-1>', self.click)
        self.canvas.bind('<MouseWheel>', self.wheel)
        self.canvas.bind('<Button-4>', lambda _: self.canvas.yview_scroll(-2, 'units'))
        self.canvas.bind('<Button-5>', lambda _: self.canvas.yview_scroll(2, 'units'))
        for event, step in (('<Up>', -1), ('<Down>', 1), ('<Prior>', -5), ('<Next>', 5)):
            self.canvas.bind(event, lambda _, delta=step: self.move(delta))
        self.canvas.bind('<Home>', lambda _: self.move(-len(self.items)))
        self.canvas.bind('<End>', lambda _: self.move(len(self.items)))
        Tooltip(self.canvas, lambda e: self.item_at(e.y)[2] if self.item_at(e.y) else '')

    def replace(self, items):
        self.items = items
        self.ids = {item[0]: index for index, item in enumerate(items)}
        if self.selected not in self.ids:
            self.selected = None
        self.draw()

    def selection(self):
        return (self.selected,) if self.selected else ()

    def selection_set(self, ident):
        previous = self.selected
        self.selected = ident if ident in self.ids else None
        if previous != self.selected:
            self.draw()
            self.on_select()

    def exists(self, ident):
        return ident in self.ids

    def item_at(self, y):
        index = int(self.canvas.canvasy(y) // self.height)
        return self.items[index] if 0 <= index < len(self.items) else None

    def click(self, event):
        self.canvas.focus_set()
        item = self.item_at(event.y)
        if item:
            self.selection_set(item[0])

    def move(self, step):
        if self.items:
            index = min(len(self.items) - 1, max(0, self.ids.get(self.selected, -1 if step > 0 else 0) + step))
            self.selection_set(self.items[index][0])
            first = self.canvas.canvasy(0)
            top = index * self.height
            viewport = self.canvas.winfo_height()
            if top < first or top + self.height > first + viewport:
                offset = top if top < first else top + self.height - viewport
                self.canvas.yview_moveto(max(0, offset) / (len(self.items) * self.height))
        return 'break'

    def wheel(self, event):
        self.canvas.yview_scroll(-event.delta if sys.platform == 'darwin' else -event.delta // 120, 'units')

    def draw(self):
        c = self.canvas
        c.delete('all')
        width = c.winfo_width()
        c.configure(scrollregion=(0, 0, width - 2, max(1, len(self.items) * self.height)),
                    yscrollincrement=max(8, self.height // 3))
        for index, (ident, title, subject, subtitle, date, state, tone, count) in enumerate(self.items):
            y = index * self.height
            if ident == self.selected:
                c.create_rectangle(1, y + 1, width - 1, y + self.height, fill=SELECT, outline='')
                c.create_rectangle(1, y + 1, 4, y + self.height, fill=PRIMARY, outline='')
            c.create_line(12, y + self.height, width - 12, y + self.height, fill=LINE)
            date_width = self.small.measure(date)
            c.create_text(13, y + 9, anchor='nw', text=ellipsis(self.title, title, width - 38 - date_width),
                          fill=INK, font=self.title)
            c.create_text(width - 13, y + 10, anchor='ne', text=date, fill=MUTED, font=self.small)
            c.create_text(13, y + 12 + self.line, anchor='nw', text=ellipsis(self.small, subtitle, width - 27),
                          fill=MUTED, font=self.small)
            status_y = y + 14 + self.line * 2
            color = TONES[tone]
            c.create_oval(13, status_y + 5, 19, status_y + 11, fill=color, outline='')
            c.create_text(25, status_y, anchor='nw', text=ellipsis(self.small, state,
                          width - 49 - self.small.measure(count)), fill=color, font=self.small)
            c.create_text(width - 13, status_y, anchor='ne', text=count, fill=MUTED, font=self.small)


class Tabs(ttk.Frame):
    def __init__(self, parent):
        super().__init__(parent)
        self.frame = ttk.Frame(self)
        self.frame.pack(fill='x')
        self.body = ttk.Frame(self)
        self.body.pack(fill='both', expand=True)
        self.tabs = []
        self.current = None

    def add(self, page, text):
        index = len(self.tabs)
        cell = ttk.Frame(self.frame)
        cell.pack(side='left')
        button = ttk.Button(cell, text=text, style='Tab.TButton', command=lambda: self.select(index))
        button.pack(fill='x')
        line = tk.Frame(cell, height=2, background=LINE)
        line.pack(fill='x')
        self.tabs.append((page, button, line))
        if self.current is None:
            self.select(index)

    def tab(self, index, text):
        self.tabs[index][1].configure(text=text)

    def select(self, index=None):
        if index is None:
            return self.current
        if self.current is not None:
            page, button, line = self.tabs[self.current]
            page.pack_forget()
            button.configure(style='Tab.TButton')
            line.configure(background=LINE)
        self.current = index
        page, button, line = self.tabs[index]
        button.configure(style='Active.Tab.TButton')
        line.configure(background=PRIMARY)
        page.pack(in_=self.body, fill='both', expand=True, pady=(8, 0))
