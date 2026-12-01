import tkinter as tk
from pathlib import Path
from tkinter import filedialog, ttk

from .ui_widgets import Tabs


class ProfileDialog:
    def __init__(self, app, first=False):
        self.app, self.first = app, first
        self.window = tk.Toplevel(app.root)
        self.window.title('Подключение почты' if first else 'Настройки')
        self.window.transient(app.root)
        self.window.resizable(True, False)
        self.window.minsize(520, 0)
        self.window.protocol('WM_DELETE_WINDOW', self.close)
        self.window.bind('<Escape>', lambda _: self.close())
        self.variables = {
            key: tk.BooleanVar(self.window, value=value) if isinstance(value, bool)
            else tk.StringVar(self.window, value=value)
            for key, value in app.profile.items()
        }
        self.variables.update(
            password=tk.StringVar(self.window), remember=tk.BooleanVar(self.window),
            storage=tk.StringVar(self.window, value=app.storage),
        )
        self.message = tk.StringVar(self.window)
        self.checking = False
        self.controls = []
        shell = ttk.Frame(self.window, padding=(24, 21, 24, 20))
        shell.pack(fill='both', expand=True)
        ttk.Label(shell, text='Подключите почту' if first else 'Настройки',
                  style='Headline.TLabel').pack(anchor='w')
        if first:
            ttk.Label(shell, text='Введите адрес ящика и пароль приложения Яндекса.',
                      style='Muted.TLabel', wraplength=480).pack(anchor='w', pady=(5, 14))
            account = ttk.Frame(shell)
            account.pack(fill='x')
            self.account(account, include_folder=False)
            advanced = ttk.Frame(shell)
            self.field(advanced, 'Папка в почте', 'folder')
            self.directory(advanced, 'Куда сохранять документы', 'storage')
            self.show_options = tk.BooleanVar(self.window)
            self.options_toggle = ttk.Checkbutton(shell, text='Выбрать почтовую папку или хранилище',
                command=lambda: self.toggle_options(advanced), variable=self.show_options)
            self.options_toggle.pack(anchor='w', pady=(0, 7))
            self.controls.append(self.options_toggle)
        else:
            tabs = Tabs(shell)
            tabs.pack(fill='x', pady=(12, 4))
            account, store, extra = [ttk.Frame(tabs, padding=12) for _ in range(3)]
            for panel, title in zip((account, store, extra), ('Почта', 'Хранилище', 'Дополнительно')):
                tabs.add(panel, text=title)
            self.account(account)
            self.directory(store, 'Папка документов', 'storage')
            self.directory(store, 'Папка резервных копий', 'backup')
            self.field(extra, 'Сервер IMAP', 'host')
            self.field(extra, 'Порт TLS', 'port')
            self.field(extra, 'Интервал проверки в минутах (0 — вручную)', 'minutes')
            self.field(extra, 'Отчётный год по умолчанию', 'period')
        self.feedback = ttk.Label(shell, textvariable=self.message, wraplength=480, style='Muted.TLabel')
        self.feedback.pack(anchor='w', fill='x', pady=(8, 2))
        self.loading = ttk.Progressbar(shell, mode='indeterminate', style='Scan.Horizontal.TProgressbar')
        footer = ttk.Frame(shell)
        footer.pack(fill='x', pady=(10, 0))
        self.submit = ttk.Button(footer, text='Подключить почту' if first else 'Сохранить',
                                 style='Primary.TButton', command=self.save)
        self.submit.pack(side='right')
        self.cancel = ttk.Button(footer, text='Открыть без подключения' if first else 'Отмена',
                                 command=self.close)
        self.cancel.pack(side='left')
        self.login_entry.focus_set()
        self.window.grab_set()
        self.window.bind('<Return>', lambda _: self.save())
        if first:
            for key in ('login', 'password'):
                self.variables[key].trace_add('write', lambda *_: self.update_submit())
            self.update_submit()

    def toggle_options(self, advanced):
        if advanced.winfo_manager():
            advanced.pack_forget()
        else:
            advanced.pack(fill='x', after=self.options_toggle)

    def field(self, parent, label, key, *, secret=False):
        ttk.Label(parent, text=label).pack(anchor='w')
        entry = ttk.Entry(parent, textvariable=self.variables[key], show='•' if secret else '', width=48)
        entry.pack(fill='x', pady=(4, 10))
        self.controls.append(entry)
        return entry

    def account(self, parent, include_folder=True):
        self.login_entry = self.field(parent, 'Адрес почты', 'login')
        self.field(parent, 'Пароль приложения', 'password', secret=True)
        remember = ttk.Checkbutton(parent, text='Запомнить пароль в системном хранилище',
                                   variable=self.variables['remember'])
        remember.pack(anchor='w', pady=(0, 9))
        self.controls.append(remember)
        if include_folder:
            self.field(parent, 'Папка в почте', 'folder')
            descendants = ttk.Checkbutton(parent, text='Проверять подпапки',
                                          variable=self.variables['descendants'])
            descendants.pack(anchor='w')
            self.controls.append(descendants)

    def directory(self, parent, title, key):
        ttk.Label(parent, text=title).pack(anchor='w')
        row = ttk.Frame(parent)
        row.pack(fill='x', pady=(4, 10))
        entry = ttk.Entry(row, textvariable=self.variables[key])
        entry.pack(side='left', fill='x', expand=True)
        choose = ttk.Button(row, text='Выбрать…', command=lambda: self.choose_directory(key))
        choose.pack(side='left', padx=(6, 0))
        self.controls.extend((entry, choose))

    def choose_directory(self, key):
        current = Path(self.variables[key].get()).expanduser()
        initial = current if current.is_dir() else current.parent
        value = filedialog.askdirectory(parent=self.window, initialdir=str(initial), mustexist=True)
        if value:
            self.variables[key].set(value)

    def save(self):
        if not self.submit.instate(('disabled',)):
            self.app.save_profile(self, {key: value.get() for key, value in self.variables.items()})

    def update_submit(self):
        complete = self.variables['login'].get().strip() and self.variables['password'].get()
        self.submit.state(('disabled',) if self.checking or self.first and not complete else ('!disabled',))

    def busy(self, message):
        self.checking = True
        self.message.set(message)
        self.update_submit()
        self.cancel.state(('disabled',))
        for control in self.controls:
            control.state(('disabled',))
        self.loading.pack(fill='x', after=self.feedback)
        self.loading.start(12)

    def failed(self, reason):
        self.checking = False
        self.loading.stop()
        self.loading.pack_forget()
        self.message.set(reason)
        self.update_submit()
        self.cancel.state(('!disabled',))
        for control in self.controls:
            control.state(('!disabled',))

    def close(self):
        if not self.app.pending:
            self.loading.stop()
            self.window.destroy()
            self.app.profile_dialog = None
            self.app.update_actions()
