import tkinter as tk
import tkinter.font as fonts
from tkinter import ttk


INK = '#172033'
MUTED = '#64748B'
CANVAS = '#F5F7FA'
PAPER = '#FFFFFF'
LINE = '#E2E8F0'
PRIMARY = '#2563EB'
SELECT = '#EFF6FF'
TONES = {'neutral': MUTED, 'info': PRIMARY, 'success': '#15803D',
         'warning': '#B45309', 'error': '#B91C1C'}
TINTS = {'neutral': CANVAS, 'info': SELECT, 'success': '#F0FDF4',
         'warning': '#FFF7ED', 'error': '#FEF2F2'}


def install(root):
    root.configure(background=CANVAS)
    style = ttk.Style(root)
    style.theme_use('clam')
    body = fonts.nametofont('TkDefaultFont')
    body.configure(size=11)
    family = body.actual('family')
    style.configure('.', background=PAPER, foreground=INK, font=body,
                    bordercolor=LINE, lightcolor=PAPER, darkcolor=PAPER, focuscolor=PRIMARY)
    style.configure('Surface.TFrame', background=CANVAS)
    style.configure('Surface.TLabel', background=CANVAS)
    style.configure('TLabel', background=PAPER, foreground=INK)
    style.configure('Muted.TLabel', foreground=MUTED)
    style.configure('Caption.TLabel', foreground=MUTED, font=(family, 10))
    style.configure('Meta.TLabel', background=CANVAS, font=(family, 11, 'bold'))
    style.configure('MetaCaption.TLabel', background=CANVAS, foreground=MUTED, font=(family, 10))
    style.configure('Headline.TLabel', font=(family, 19, 'bold'))
    style.configure('Section.TLabel', font=(family, 15, 'bold'))
    style.configure('App.TLabel', font=(family, 14, 'bold'))
    for tone, color in TONES.items():
        style.configure(f'{tone}.Status.TLabel', foreground=color, background=TINTS[tone], padding=(8, 4))
    style.configure('TButton', background=PAPER, padding=(9, 6), borderwidth=1, relief='flat')
    style.map('TButton', background=[('disabled', CANVAS), ('pressed', '#DBEAFE'), ('active', SELECT)],
              foreground=[('disabled', MUTED)], bordercolor=[('focus', PRIMARY), ('!focus', LINE)])
    style.configure('Primary.TButton', background=PRIMARY, foreground=PAPER, font=(family, 11, 'bold'))
    style.map('Primary.TButton', background=[('disabled', '#EEF2F7'), ('pressed', '#1E40AF'), ('active', '#1D4ED8')],
              foreground=[('disabled', MUTED), ('!disabled', PAPER)])
    style.configure('TMenubutton', background=PAPER, padding=(8, 6), borderwidth=1, relief='flat')
    style.configure('TEntry', fieldbackground=PAPER, padding=5, borderwidth=1)
    style.configure('TCombobox', fieldbackground=PAPER, padding=4, borderwidth=1)
    style.map('TCombobox', fieldbackground=[('readonly', PAPER)], foreground=[('readonly', INK)],
              selectbackground=[('readonly', SELECT)], selectforeground=[('readonly', INK)])
    style.configure('Treeview', background=PAPER, fieldbackground=PAPER,
                    rowheight=max(33, body.metrics('linespace') + 15), borderwidth=0)
    style.map('Treeview', background=[('selected', SELECT)], foreground=[('selected', INK)])
    style.configure('Treeview.Heading', background=CANVAS, foreground=MUTED, relief='flat',
                    padding=(6, 8), font=(family, 10, 'bold'))
    style.configure('Tab.TButton', borderwidth=0, padding=(9, 8), foreground=MUTED)
    style.configure('Active.Tab.TButton', foreground=PRIMARY, font=(family, 11, 'bold'))
    style.configure('Scan.Horizontal.TProgressbar', troughcolor=CANVAS, background=PRIMARY,
                    lightcolor=PRIMARY, darkcolor=PRIMARY, borderwidth=0, thickness=3)
    style.configure('TPanedwindow', background=LINE, sashthickness=5)
    style.configure('TSeparator', background=LINE)
    root.option_add('*TCombobox*Listbox.background', PAPER)
    root.option_add('*TCombobox*Listbox.foreground', INK)
    root.option_add('*TCombobox*Listbox.selectBackground', SELECT)
    root.option_add('*TCombobox*Listbox.selectForeground', INK)


def ellipsis(font, value, width):
    value = ' '.join(value.split())
    if font.measure(value) <= width:
        return value
    low, high = 0, len(value)
    while low < high:
        middle = (low + high + 1) // 2
        if font.measure(value[:middle] + '…') <= width:
            low = middle
        else:
            high = middle - 1
    return value[:low] + '…'


class Tooltip:
    def __init__(self, widget, text):
        self.widget, self.text = widget, text
        self.job = self.popup = None
        self.position = None
        widget.bind('<Motion>', self.schedule, add=True)
        for event in ('<Leave>', '<Button>', '<Destroy>'):
            widget.bind(event, self.hide, add=True)

    def schedule(self, event):
        position = (event.x_root, event.y_root)
        if position == self.position:
            return
        self.hide()
        self.position = position
        if value := self.text(event):
            self.job = self.widget.after(650, self.show, value)

    def show(self, value):
        self.job = None
        x, y = self.position
        self.popup = tk.Toplevel(self.widget)
        self.popup.wm_overrideredirect(True)
        ttk.Label(self.popup, text=value, wraplength=480, padding=(9, 6), style='MetaCaption.TLabel').pack()
        self.popup.update_idletasks()
        x = min(x + 12, self.widget.winfo_screenwidth() - self.popup.winfo_reqwidth())
        y = min(y + 17, self.widget.winfo_screenheight() - self.popup.winfo_reqheight())
        self.popup.wm_geometry(f'+{max(0, x)}+{max(0, y)}')

    def hide(self, _event=None):
        self.position = None
        if self.job:
            self.widget.after_cancel(self.job)
            self.job = None
        if self.popup:
            self.popup.destroy()
            self.popup = None
