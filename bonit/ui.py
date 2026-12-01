import os
import queue
import subprocess
import sys
import threading
import tkinter as tk
import tkinter.font as fonts
import webbrowser
from concurrent.futures import Future
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path
from tkinter import filedialog, messagebox, simpledialog, ttk

from . import imap
from .filenames import display_name
from .message import web_link
from .model import Register
from .regions import normalized, region_label, region_options
from .ui_forms import file_form, letter_form
from .settings import credential, saved_storage
from .ui_profile import ProfileDialog
from .ui_style import INK, PAPER, PRIMARY, TONES, Tooltip, ellipsis, install
from .ui_widgets import InboxList, Tabs


FILE_STATES = {'stored': 'Сохранён', 'pending': 'Ждёт записи', 'hold': 'Заблокирован',
               'conflict': 'Конфликт', 'missing': 'Нет копии', 'unavailable': 'Недоступен'}
REVIEWS = {'pending': 'На проверке', 'accepted': 'Принят', 'previous': 'Предыдущая версия',
           'duplicate': 'Повтор'}
LINK_STATES = {'pending': 'Ожидает добавления', 'added': 'Файл добавлен', 'ignored': 'Закрыта оператором'}


FILTERS = ('Все письма', 'Требуют действий', 'Ожидают файлы', 'На проверке', 'Обработанные', 'Ошибки')
MOSCOW = timezone(timedelta(hours=3), 'МСК')


def mail_date(row):
    for value, fmt in ((row['received'], '%d-%b-%Y %H:%M:%S %z'), (row['sent'], ''), (row['registered'], '%Y-%m-%d %H:%M:%S')):
        if not value:
            continue
        try:
            # IMAP month names are English, regardless of the operator's locale.
            if fmt.startswith('%d'):
                date = parsedate_to_datetime(value.replace('-', ' ', 2))
            else:
                date = datetime.strptime(value, fmt) if fmt else parsedate_to_datetime(value)
            return (date if date.tzinfo else date.replace(tzinfo=timezone.utc)).astimezone(MOSCOW)
        except (ValueError, TypeError, OverflowError):
            continue
    return None


def mail_state(row):
    if row['errors']:
        return 'Ошибка обработки', 'error'
    if row['pending_links']:
        return 'Ожидает файлы', 'info'
    if row['pending_review'] and (not row['region'] or not row['region_confirmed'] and
                                  set(filter(None, row['region_evidence'].split(', '))) - {row['region']}):
        return ('Уточнить регион' if row['region_evidence'] else 'Не определён регион'), 'warning'
    if row['pending_review'] or not row['parsed']:
        return 'На проверке', 'warning'
    return ('Обработано', 'success') if row['count_files'] else ('Переписка', 'neutral')


def file_state(row):
    if row['archive_state'] == 'issues':
        return 'Ошибка архива', 'error'
    if row['state'] != 'stored':
        return FILE_STATES.get(row['state'], row['state']), 'info' if row['state'] == 'pending' else 'error'
    if row['archive_state']:
        return 'Контейнер', 'neutral'
    if row['source'] == 'original' or row['file_format'] == '.eml':
        return 'Оригинал' if row['source'] == 'original' else 'Материал письма', 'neutral'
    if row['review'] == 'accepted':
        return 'Принят', 'success'
    if row['review'] != 'pending':
        return REVIEWS.get(row['review'], row['review']), 'neutral'
    return ('На проверке' if row['kind'] else 'Не определён'), 'warning'


class Main:
    def __init__(self, root, data):
        self.root, self.data = root, data
        self.stop = threading.Event()
        self.requests, self.events = queue.Queue(), queue.Queue()
        self.thread = threading.Thread(target=self.worker, daemon=False)
        self.thread.start()
        self.pending = False
        self.profile_dialog = None
        self.loading_email = None
        self.scanning = False
        self.scan_thread = None
        self.scan_dirty = False
        self.checked_at = ''
        self.storage_available = None
        self.mail_state = 'Почта не проверена'
        self.connections = tk.StringVar()
        self.last_check = tk.StringVar(value='Последняя проверка · —')
        self.progress_mode = ''
        self.closing = False
        self.active_email = None
        self.profile, self.secret = {}, ''
        self.headers, self.files, self.links = {}, {}, {}
        self.status = tk.StringVar(value='Открываю реестр…')
        self.search = tk.StringVar()
        self.progress_label = tk.StringVar()
        self.list_caption = tk.StringVar(value='Письма')
        self.file_hint = tk.StringVar()
        self.link_hint = tk.StringVar()
        root.title('Приём племенной отчётности')
        root.geometry('1200x740')
        root.minsize(920, 600)
        install(root)
        root.protocol('WM_DELETE_WINDOW', self.close)
        self.layout()
        root.after(100, self.poll)
        root.after(1000, self.tick)
        self.run(self.initial, self.loaded, 'Открываем реестр', show_progress=True)

    def layout(self):
        outer = ttk.Frame(self.root)
        outer.pack(fill='both', expand=True)
        header = ttk.Frame(outer, padding=(16, 10))
        header.pack(fill='x')
        brand = ttk.Frame(header)
        brand.pack(side='left', anchor='w')
        ttk.Label(brand, text='Приём отчётности', style='App.TLabel').pack(anchor='w')
        ttk.Label(brand, textvariable=self.connections, style='Caption.TLabel').pack(anchor='w', pady=(3, 0))
        self.tools = self.menu_button(header, 'Инструменты', (
            ('Импорт письма .eml…', self.import_eml),
            ('Сверить хранилище', self.recovery), ('Создать копию базы', self.backup),
            ('Проверить подключение', lambda: self.sync(check_only=True)),
        ))
        self.settings_button = ttk.Button(header, text='Настройки', command=self.settings)
        self.scan_button = ttk.Button(header, text='Проверить почту', style='Primary.TButton', command=self.sync)
        self.settings_button.pack(side='right')
        self.tools.pack(side='right', padx=8)
        self.scan_button.pack(side='right')

        ttk.Separator(outer).pack(fill='x')
        footer = ttk.Frame(outer, padding=(14, 6), style='Surface.TFrame')
        footer.pack(side='bottom', fill='x')
        ttk.Label(footer, textvariable=self.last_check, style='MetaCaption.TLabel').pack(side='left')
        self.footer = ttk.Label(footer, textvariable=self.status, style='MetaCaption.TLabel')
        self.footer.pack(side='left', padx=(14, 8), fill='x', expand=True)
        Tooltip(self.footer, lambda _: self.status.get())
        ttk.Label(footer, textvariable=self.progress_label, style='MetaCaption.TLabel').pack(side='right')
        self.progress = ttk.Progressbar(outer, style='Scan.Horizontal.TProgressbar')
        self.progress.pack(side='bottom', fill='x')
        ttk.Separator(outer).pack(side='bottom', fill='x')

        self.panes = ttk.Panedwindow(outer, orient='horizontal')
        self.panes.pack(fill='both', expand=True)
        left = ttk.Frame(self.panes, padding=(12, 12, 10, 8))
        right = ttk.Frame(self.panes, padding=(14, 12, 14, 8))
        self.panes.add(left, weight=1)
        self.panes.add(right, weight=2)
        self.panes.bind('<Map>', lambda _: self.panes.after_idle(self.position_panes))
        head = ttk.Frame(left)
        head.pack(fill='x', pady=(0, 7))
        ttk.Label(head, text='Входящие', style='Section.TLabel').pack(side='left')
        ttk.Label(head, textvariable=self.list_caption, style='Caption.TLabel').pack(side='right')
        search_row = ttk.Frame(left)
        search_row.pack(fill='x', pady=(0, 6))
        ttk.Label(search_row, text='Поиск').pack(side='left', padx=(0, 6))
        self.search_entry = ttk.Entry(search_row, textvariable=self.search, width=12)
        self.search_entry.pack(side='left', fill='x', expand=True)
        self.filter = ttk.Combobox(left, state='readonly', values=FILTERS, width=17)
        self.filter.current(0)
        self.filter.pack(anchor='w', pady=(0, 8))
        self.filter.bind('<<ComboboxSelected>>', lambda _: self.render_inbox())
        self.inbox = InboxList(left, self.select_email)
        self.inbox.pack(fill='both', expand=True)
        self.search.trace_add('write', lambda *_: self.render_inbox())

        heading = ttk.Frame(right)
        heading.pack(fill='x')
        self.letter_status = ttk.Label(heading)
        self.letter_status.pack(side='right', anchor='n', padx=(8, 0))
        self.subject = ttk.Label(heading, text='Выберите письмо', style='Headline.TLabel', wraplength=480)
        self.subject.pack(side='left', fill='x', expand=True, anchor='w')
        Tooltip(self.subject, lambda _: self.headers[self.active_email]['subject'] if self.current_email() else '')
        self.detail_label = ttk.Label(right, style='Muted.TLabel', wraplength=620)
        self.detail_label.pack(fill='x', pady=(4, 9))
        self.letter_row = ttk.Frame(right, style='Surface.TFrame', padding=(10, 7))
        self.meta, self.meta_captions = [], []
        for column, label in enumerate(('Регион', 'Отчётный год', 'Документы')):
            caption = ttk.Label(self.letter_row, text=label, style='MetaCaption.TLabel')
            caption.grid(row=0, column=column, sticky='w', padx=(0, 9))
            self.meta_captions.append(caption)
            value = ttk.Label(self.letter_row, style='Meta.TLabel')
            value.grid(row=1, column=column, sticky='w', padx=(0, 9))
            self.letter_row.columnconfigure(column, weight=1)
            self.meta.append(value)
        self.letter_region = ttk.Button(self.letter_row, text='Изменить…', command=self.edit_letter)
        self.letter_region.grid(row=0, column=3, rowspan=2, sticky='e')
        self.notebook = Tabs(right)
        assets, cloud, body, reports, history = [ttk.Frame(self.notebook) for _ in range(5)]
        for frame, title in zip((assets, cloud, body, reports, history),
                ('Документы', 'Облачные файлы', 'Письмо', 'Комплектность', 'История')):
            self.notebook.add(frame, text=title)

        file_actions = ttk.Frame(assets)
        file_actions.pack(fill='x', pady=(0, 7))
        self.file_buttons = {
            'add': ttk.Button(file_actions, text='+ Добавить файлы', command=self.add_files),
            'edit': ttk.Button(file_actions, text='Уточнить тип', command=self.edit_file),
            'open': ttk.Button(file_actions, text='Открыть', command=self.open_file),
            'retry': ttk.Button(file_actions, text='Повторить', command=self.retry),
            'accept': ttk.Button(file_actions, text='Принять выбранные', style='Primary.TButton', command=self.accept),
        }
        self.file_buttons['accept'].pack(side='right')
        for action in ('add', 'edit', 'open', 'retry'):
            self.file_buttons[action].pack(side='left', padx=(0, 5))
        for name, button in self.file_buttons.items():
            Tooltip(button, lambda _, key=name: self.action_hint(key))
        self.file_box = ttk.Frame(assets, style='Surface.TFrame', padding=(9, 6))
        self.file_box.pack(side='bottom', fill='x', pady=(7, 0))
        self.details_button = ttk.Button(self.file_box, text='Подробности…', command=self.file_details)
        self.details_button.pack(side='right')
        self.file_info = ttk.Label(self.file_box, style='Meta.TLabel')
        self.file_info.pack(anchor='w', fill='x')
        self.file_note = ttk.Label(self.file_box, textvariable=self.file_hint, style='MetaCaption.TLabel')
        self.file_note.pack(anchor='w', fill='x', pady=(2, 0))
        self.assets = self.tree(assets, ('Тип документа', 'Статус'),
                                (max(188, fonts.nametofont('TkDefaultFont').measure('Сопроводительное письмо') + 18),
                                 137), document=True)
        self.assets.bind('<<TreeviewSelect>>', self.select_file)
        self.assets.bind('<Button-1>', self.check_file, add=True)
        Tooltip(self.assets, lambda e: self.files.get(self.assets.identify_row(e.y), {}).get('name', ''))
        self.assets.bind('<Configure>', lambda _: self.root.after_idle(self.fit_filenames))
        self.assets.bind('<ButtonRelease-1>', lambda _: self.root.after_idle(self.fit_filenames), add=True)
        self.file_icons = {}

        cloud_actions = ttk.Frame(cloud)
        cloud_actions.pack(fill='x', pady=(0, 7))
        self.cloud_buttons = {
            'open': ttk.Button(cloud_actions, text='Открыть ссылку', command=self.open_link),
            'add': ttk.Button(cloud_actions, text='Добавить скачанный файл…', command=lambda: self.add_files(True)),
            'ignore': self.menu_button(cloud_actions, 'Ещё', (('Закрыть ожидание с причиной…', self.ignore),)),
        }
        for button in self.cloud_buttons.values():
            button.pack(side='left', padx=(0, 6))
        self.cloud_note = ttk.Label(cloud, textvariable=self.link_hint, style='Muted.TLabel')
        self.cloud_note.pack(anchor='w', fill='x', pady=(0, 6))
        Tooltip(self.cloud_note, lambda _: self.selected_link()['url'] if self.selected_link() else self.link_hint.get())
        self.cloud = self.tree(cloud, ('Источник', 'Файл или ссылка', 'Состояние'), (110, 266, 146))
        self.cloud_table = self.cloud.master
        self.cloud.bind('<<TreeviewSelect>>', lambda _: self.update_actions())
        Tooltip(self.cloud, lambda e: self.links.get(self.cloud.identify_row(e.y), {}).get('url', ''))
        self.body, self.coverage, self.history = self.text(body), self.text(reports), self.text(history)

        right.bind('<Configure>', self.resize_right)
        modifier = 'Command' if sys.platform == 'darwin' else 'Control'
        shortcut = '⌘' if sys.platform == 'darwin' else 'Ctrl+'
        Tooltip(self.search_entry, lambda _: f'Поиск по теме, отправителю и региону · {shortcut}F')
        Tooltip(self.scan_button, lambda _: 'Проверка почты идёт' if self.scanning else f'Проверить почту · {shortcut}R')
        self.root.bind(f'<{modifier}-f>', lambda _: self.focus_search())
        self.root.bind(f'<{modifier}-r>', lambda _: self.sync())
        self.assets.bind(f'<{modifier}-a>', self.select_documents)
        self.assets.bind('<space>', self.toggle_document)
        self.assets.bind('<Return>', lambda _: self.edit_file() if not self.pending else None)
        self.assets.bind(f'<{modifier}-Return>', lambda _: self.accept() if not self.pending else None)
        self.update_actions()

    def resize_right(self, event):
        if event.widget is self.panes or not hasattr(self, 'subject'):
            return
        self.subject.configure(wraplength=max(180, event.width - 188))
        self.detail_label.configure(wraplength=max(200, event.width - 36))
        self.file_note.configure(wraplength=max(200, event.width - 160))
        self.file_info.configure(wraplength=max(200, event.width - 160))
        self.cloud_note.configure(wraplength=max(200, event.width - 34))
        self.meta[0].configure(wraplength=max(105, event.width // 3))
        self.file_buttons['retry'].configure(text='Повторить' if event.width > 600 else '↻')

    def file_icon(self, row, checked=False):
        selectable = self.is_document(row)
        ext = row['file_format']
        if row['archive_state']:
            tone = 'warning'
        elif ext == '.pdf':
            tone = 'error'
        elif ext in {'.csv', '.xls', '.xlsx', '.ods'}:
            tone = 'success'
        elif ext in {'.mdb', '.fdb', '.db'}:
            tone = 'info'
        else:
            tone = 'neutral'
        key = selectable, checked, tone
        if key in self.file_icons:
            return self.file_icons[key]
        offset = 21 if selectable else 0
        icon = tk.PhotoImage(master=self.root, width=offset + 18, height=16)
        if selectable:
            border = PRIMARY if checked else '#94A3B8'
            icon.put(border, to=(0, 1, 14, 15))
            icon.put(PRIMARY if checked else PAPER, to=(1, 2, 13, 14))
            if checked:
                for x, y in ((3, 8), (4, 9), (5, 10), (6, 9), (7, 8), (8, 7), (9, 6), (10, 5)):
                    icon.put(PAPER, to=(x, y, x + 1, y + 2))
        color = TONES[tone]
        for x1, y1, x2, y2 in ((1, 1, 10, 2), (1, 1, 2, 15), (1, 14, 13, 15),
                                (12, 4, 13, 15), (4, 8, 10, 9), (4, 11, 10, 12)):
            icon.put(color, to=(offset + x1, y1, offset + x2, y2))
        for index in range(4):
            icon.put(color, to=(offset + 9 + index, 1 + index, offset + 10 + index, 2 + index))
        self.file_icons[key] = icon
        return icon

    def fit_filenames(self):
        if not self.assets.winfo_exists():
            return
        font = fonts.nametofont('TkDefaultFont')
        width = self.assets.column('#0', 'width')
        for ident, f in self.files.items():
            parent, level = self.assets.parent(ident), 0
            while parent:
                level += 1
                parent = self.assets.parent(parent)
            fitted = ellipsis(font, f['name'], max(20, width - 63 - level * 20))
            self.assets.item(ident, text=fitted)
        if link := self.selected_link():
            self.link_hint.set(ellipsis(font, link['url'], max(120, self.cloud.winfo_width() - 20)))

    def check_file(self, event):
        tree = self.assets
        ident = tree.identify_row(event.y)
        if tree.identify_region(event.x, event.y) == 'heading' and tree.identify_column(event.x) == '#0':
            if event.x < 35:
                return self.select_documents(event)
        if ident in self.files and tree.identify_element(event.x, event.y).endswith('image'):
            tree.focus(ident)
            return self.toggle_document(event)

    def toggle_document(self, _=None):
        ident = self.assets.focus()
        if self.is_document(self.files.get(ident)):
            callback = self.assets.selection_remove if ident in self.assets.selection() else self.assets.selection_add
            callback(ident)
        return 'break'

    def select_documents(self, _=None):
        document_ids = []
        def visit(parent):
            for ident in self.assets.get_children(parent):
                if self.is_document(self.files.get(ident)):
                    document_ids.append(ident)
                if self.assets.item(ident, 'open'):
                    visit(ident)
        visit('')
        self.assets.selection_set(() if set(document_ids) == set(self.assets.selection()) else document_ids)
        return 'break'

    def focus_search(self):
        self.search_entry.focus_set()
        self.search_entry.selection_range(0, 'end')
        return 'break'

    def position_panes(self):
        if not getattr(self, 'panes_positioned', False) and self.panes.winfo_width() > 1:
            self.panes.sashpos(0, round(self.panes.winfo_width() * .30))
            self.panes_positioned = True

    def menu_button(self, parent, label, commands):
        widget = ttk.Menubutton(parent, text=label)
        menu = tk.Menu(widget, tearoff=False)
        for text, command in commands:
            menu.add_command(label=text, command=command)
        widget.configure(menu=menu)
        return widget

    def current_email(self):
        return self.active_email if self.inbox.selection() == (self.active_email,) else None

    @staticmethod
    def is_document(row):
        return bool(row and row['source'] != 'original' and not row['archive_state'] and row['file_format'] != '.eml')

    def update_actions(self):
        ready = bool(self.profile) and not self.pending and not self.closing and self.profile_dialog is None
        email = self.headers.get(self.current_email())
        for widget, enabled in ((self.scan_button, ready and not self.scanning),
                                (self.settings_button, ready and not self.scanning),
                                (self.tools, ready),
                                (self.letter_region, ready and email)):
            widget.state(('!disabled',) if enabled else ('disabled',))
        self.scan_button.configure(text='Проверяем почту…' if self.scanning else
                                   'Проверить почту' if self.profile.get('login') else 'Подключить почту')
        storage = ('Хранилище доступно' if self.storage_available else 'Хранилище недоступно'
                   if self.storage_available is False else 'Хранилище проверяется')
        self.connections.set(f'{self.mail_state}  ·  {storage}')
        rows = self.selected_files()
        single = rows[0] if len(rows) == 1 else None
        options, hint = document_actions(single, email)
        actionable = [f for f in rows if self.is_document(f) and f['state'] == 'stored'
                      and f['review'] == 'pending']
        if len(rows) > 1:
            options = ['edit', 'accept'] if actionable else []
            hint = 'Уточните тип или примите готовые документы.' if actionable else 'Выберите документы на проверке.'
            if any(f['state'] not in {'stored', 'hold'} or f['archive_state'] == 'issues' for f in rows):
                options.append('retry')
        if self.pending and email:
            hint = 'Операция с реестром выполняется. Действия скоро станут доступны.'
        self.file_hint.set(hint if email else '')
        for name, button in self.file_buttons.items():
            allowed = name in options or name == 'add' and email
            button.state(('!disabled',) if ready and email and allowed else ('disabled',))
        self.details_button.state(('!disabled',) if single else ('disabled',))
        link = self.selected_link()
        self.link_hint.set('В письме нет ссылок на облачные файлы' if not self.links else
                           'Выберите ссылку, чтобы открыть её или добавить скачанный файл.' if not link else
                           ellipsis(fonts.nametofont('TkDefaultFont'), link['url'], max(140, self.cloud.winfo_width() - 22)))
        for name, widget in self.cloud_buttons.items():
            allowed = link and (name == 'open' or link['status'] == 'pending')
            widget.state(('!disabled',) if ready and allowed else ('disabled',))

    def action_hint(self, name):
        if self.pending:
            return 'Дождитесь окончания операции с реестром.'
        files = self.selected_files()
        if name == 'add':
            return 'Добавить локальные файлы к выбранному письму.'
        if name == 'open':
            return 'Выберите один сохранённый файл.' if len(files) != 1 else self.file_hint.get()
        if name == 'retry':
            return 'Выберите файл с ошибкой обработки или недоступной копией.'
        return self.file_hint.get()

    def tree(self, parent, names, widths, *, document=False):
        frame = ttk.Frame(parent)
        frame.pack(fill='both', expand=True)
        vertical = ttk.Scrollbar(frame)
        view = ttk.Treeview(frame, columns=names, show='tree headings' if document else 'headings',
                            selectmode='extended' if document else 'browse', yscrollcommand=vertical.set)
        vertical.configure(command=view.yview)
        view.grid(column=0, row=0, sticky='nsew')
        vertical.grid(column=1, row=0, sticky='ns')
        frame.columnconfigure(0, weight=1)
        frame.rowconfigure(0, weight=1)
        if document:
            view.heading('#0', text='□   Имя документа', anchor='w')
            view.column('#0', width=260, minwidth=124)
        for name, width in zip(names, widths):
            view.heading(name, text=name, anchor='w')
            view.column(name, width=width, minwidth=80, stretch=not document)
        for tone, color in TONES.items():
            view.tag_configure(tone, foreground=color)
        view.tag_configure('alternate', background='#F8FAFC')
        return view

    def text(self, parent):
        scrollbar = ttk.Scrollbar(parent)
        scrollbar.pack(side='right', fill='y')
        text = tk.Text(parent, wrap='word', relief='flat', background=PAPER, foreground=INK,
                       padx=10, pady=10, yscrollcommand=scrollbar.set, state='disabled')
        text.pack(fill='both', expand=True)
        scrollbar.configure(command=text.yview)
        return text

    @staticmethod
    def write(widget, content):
        widget.configure(state='normal')
        widget.delete('1.0', 'end')
        widget.insert('1.0', content)
        widget.configure(state='disabled')

    def worker(self):
        register = None
        try:
            register = Register(self.data, saved_storage(self.data))
            while True:
                job = self.requests.get()
                if job is None:
                    break
                operation, callback = job
                try:
                    value = operation(register)
                    if isinstance(callback, Future):
                        callback.set_result(value)
                    else:
                        self.events.put(('success', value, callback))
                except Exception as exc:
                    if isinstance(callback, Future):
                        callback.set_exception(exc)
                    else:
                        self.events.put(('error', str(exc), None))
        except Exception as exc:
            self.events.put(('fatal', str(exc), None))
        finally:
            if register:
                register.close()

    def run(self, action, callback=None, label=None, quiet=False, *, show_progress=False, on_error=None):
        if self.pending or self.closing:
            return False
        self.pending = True
        self.on_error = on_error
        if show_progress:
            self.render_progress(imap.ScanProgress(label or 'Выполняем операцию'))
        elif label and not quiet:
            self.status.set(label)
        self.update_actions()
        self.requests.put((action, callback))
        return True

    def render_progress(self, progress, *, scan=False):
        if not scan:
            self.status.set(progress.message)
            if self.scanning:
                return
        mode = 'indeterminate' if progress.total is None else 'determinate'
        if mode != self.progress_mode:
            self.progress.stop()
            self.progress.configure(mode=mode)
            if mode == 'indeterminate':
                self.progress.start(12)
            self.progress_mode = mode
        if progress.total is None:
            self.progress_label.set(progress.message if scan else '')
        else:
            total = progress.total
            done = progress.done or 0
            percentage = int(100 * done / total) if total else 100
            self.progress.configure(maximum=100, value=percentage)
            title = 'Проверка почты · ' if scan else ''
            self.progress_label.set(f'{title}{done} из {total} · {percentage}%')

    def end_progress(self):
        self.progress.stop()
        self.progress.configure(mode='determinate', value=0)
        self.progress_mode = ''
        self.progress_label.set('')

    def poll(self):
        while True:
            try:
                kind, value, callback = self.events.get_nowait()
            except queue.Empty:
                break
            if kind in {'progress', 'scan_progress'}:
                if not self.closing:
                    self.render_progress(value, scan=kind == 'scan_progress')
                continue
            if kind == 'scan_finished':
                self.scanning = False
                self.scan_thread = None
                if not self.closing:
                    self.end_progress()
                    self.scan_finished(value)
                continue
            self.pending = False
            if self.closing:
                continue
            if not self.scanning:
                self.end_progress()
            self.update_actions()
            if kind in {'error', 'fatal'}:
                self.status.set(value)
                if self.on_error and kind != 'fatal':
                    self.on_error(value)
                else:
                    messagebox.showerror('Операция прервана', value, parent=self.root)
                if kind == 'fatal':
                    self.close()
            elif callback:
                callback(value)
            self.select_email()
        if not self.pending and not self.closing and self.scan_dirty:
            self.scan_dirty = False
            self.refresh()
        if self.closing and not self.thread.is_alive() and self.scan_thread is None:
            self.root.destroy()
        else:
            self.root.after(70, self.poll)

    def initial(self, reg):
        notifications = []
        try:
            reg.recover(verify_all=False)
        except (OSError, ValueError) as exc:
            notifications.append(str(exc))
        try:
            reg.backup_today()
        except (OSError, ValueError) as exc:
            notifications.append(str(exc))
        reg.refresh_regions()
        return (reg.profile(), str(reg.storage), reg.inbox(), notifications,
                not reg.storage_problem(), reg.last_mail_check())

    def loaded(self, value):
        self.profile, self.storage, headers, notifications, self.storage_available, checked = value
        if checked:
            self.last_check.set(f'Последняя проверка · {checked} МСК')
        self.mail_state = 'Почта настроена' if self.profile.get('login') else 'Почта не подключена'
        self.show_inbox(headers)
        self.status.set(' · '.join(notifications) if notifications else
                        'Почта настроена. Нажмите «Проверить почту».' if self.profile['login']
                        else 'Подключите почту или импортируйте письмо .eml через «Инструменты».')
        self.next_sync = 0
        self.update_actions()
        if not self.profile['login'] and not getattr(self, 'intro_seen', False):
            self.intro_seen = True
            self.root.after_idle(lambda: self.settings(first=True))

    def refresh(self):
        checked, self.checked_at = self.checked_at, ''

        def read(reg):
            if checked:
                reg.last_mail_check(checked)
            return reg.inbox(), reg.storage_problem()

        def display(result):
            rows, problem = result
            if problem and self.storage_available:
                self.status.set(f'Ошибка хранилища · {problem}')
            self.storage_available = not problem
            self.show_inbox(rows)
            self.update_actions()

        if not self.run(read, display):
            self.checked_at = checked

    def show_inbox(self, headers):
        self.headers = {row['id']: row for row in headers}
        self.render_inbox()
        if ident := self.current_email():
            self.load_detail(ident)

    def render_inbox(self):
        term = normalized(self.search.get()).strip().split()
        selected_filter = self.filter.current()
        items = []
        dates = {ident: mail_date(row) for ident, row in self.headers.items()}
        for ident in sorted(self.headers, key=lambda x: dates[x] or datetime.min.replace(tzinfo=MOSCOW), reverse=True):
            row = self.headers[ident]
            title = region_label(row['region'])
            if title and ' — ' in title:
                title = title.split(' — ', 1)[1]
            subject = row['subject'] or '(Без темы)'
            haystack = normalized(' '.join((subject, row['sender'], row['region'], title, row['period'])))
            if any(word not in haystack for word in term):
                continue
            state, tone = mail_state(row)
            error = bool(row['errors'])
            waiting = bool(row['pending_links'])
            review = bool(row['pending_review'] or not row['parsed'])
            matches = (True, error or waiting or review, waiting, review, not (error or waiting or review), error)
            if selected_filter >= 0 and not matches[selected_filter]:
                continue
            date = dates[ident]
            count = f"{row['count_files']} док." if row['count_files'] else (
                f"{row['count_links']} ссыл." if row['count_links'] else f"{row['count_archives']} арх."
                if row['count_archives'] else '')
            items.append((ident, title or subject, subject,
                          f"{subject} · {row['sender']}" if title else row['sender'],
                          date.strftime('%d.%m.%y') if date else '—', state, tone, count))
        self.inbox.replace(items)
        self.list_caption.set(f'{len(items)} из {len(self.headers)}')
        self.select_email()

    def clear_detail(self):
        self.active_email = None
        self.files, self.links = {}, {}
        self.letter_row.pack_forget()
        self.notebook.pack_forget()
        self.letter_status.configure(text='', style='TLabel')
        self.update_actions()

    def select_email(self, _event=None):
        selection = self.inbox.selection()
        ident = selection[0] if selection else None
        if not ident or self.active_email != ident:
            self.clear_detail()
            self.subject.configure(text='Открываем письмо…' if ident else
                                   'Выберите письмо' if self.inbox.items else
                                   'Письма не найдены' if self.headers else 'Писем пока нет')
            self.detail_label.configure(text='' if ident or self.inbox.items else
                                       'Измените поиск или фильтр.' if self.headers else
                                       'Проверьте почту или импортируйте письмо .eml.')
        if ident and not self.pending and not self.closing and self.active_email != ident:
            self.load_detail(ident)

    def load_detail(self, ident):
        if self.pending or self.inbox.selection() != (ident,):
            return

        def read(reg):
            email, files, links = reg.detail(ident)
            if email is None:
                return None
            files = [dict(row) for row in files]
            for file in files:
                for key in ('name', 'relative_name'):
                    file[key] = display_name(file[key])
                file['duplicates'] = reg.duplicates(file)
            coverage = reg.coverage(email['region'], email['period']) if email['region'] and email['period'] else None
            return email, files, links, coverage, reg.history(ident)

        def failed(reason):
            self.loading_email = None
            if self.inbox.selection() == (ident,):
                self.inbox.selection_set(None)
                self.status.set(f'Письмо не открылось · {reason}')

        self.loading_email = ident
        self.run(read, self.show_detail, on_error=failed)

    def show_detail(self, value):
        ident, self.loading_email = self.loading_email, None
        if value is None:
            if self.inbox.selection() == (ident,):
                self.inbox.selection_set(None)
            return
        email, files, links, coverage, history = value
        if self.inbox.selection() != (email['id'],):
            return
        previous = self.assets.selection() if self.active_email == email['id'] else ()
        def open_items(parent=''):
            for item in self.assets.get_children(parent):
                if self.assets.item(item, 'open'):
                    yield item
                yield from open_items(item)
        opened = set(open_items())
        previous_link = self.cloud.selection() if self.active_email == email['id'] else ()
        first_open = self.active_email != email['id']
        self.active_email = email['id']
        if not self.letter_row.winfo_manager():
            self.letter_row.pack(fill='x', pady=(0, 7))
            self.notebook.pack(fill='both', expand=True)
        self.files = {f['id']: f for f in files}
        self.links = {str(link['id']): link for link in links}
        status, tone = mail_state(self.headers[email['id']])
        self.letter_status.configure(text=status, style=f'{tone}.Status.TLabel')
        title = email['subject'] or '(Без темы)'
        self.subject.configure(text=title if len(title) < 126 else title[:123] + '…')
        date = mail_date(email)
        self.detail_label.configure(text=(email['sender'] or 'Отправитель неизвестен') + '\n' +
                                    (f"Получено {date:%d.%m.%Y, %H:%M} МСК" if date else 'Дата неизвестна'))
        count = sum(self.is_document(f) for f in files)
        self.meta_captions[0].configure(text='Регион · подтверждён' if email['region_confirmed'] else
                                       'Регион · авто' if email['region'] else 'Регион')
        self.meta[0].configure(text=region_label(email['region']) or 'Не определён')
        self.meta[1].configure(text=email['period'] or 'Не указан')
        self.meta[2].configure(text=f'{count} получено')
        self.assets.delete(*self.assets.get_children())
        self.technical = 'technical'
        visible = 0
        for f in files:
            tech = not f['parent_id'] and (f['source'] == 'original' or f['file_format'] == '.eml')
            if tech and not self.assets.exists(self.technical):
                self.assets.insert('', 'end', iid=self.technical, text='Материалы письма',
                                   open=self.technical in opened, tags=('neutral',))
            status, tone = file_state(f)
            parent = (f['parent_id'] if f['parent_id'] and self.assets.exists(f['parent_id']) else
                      self.technical if tech else '')
            if parent in self.files:
                prefix = self.files[parent]['relative_name'] + '/'
                if f['relative_name'].startswith(prefix):
                    path = f['relative_name'][len(prefix):].split('/')[:-1]
                    for folder in path:
                        folder_id = 'folder:' + parent + '/' + folder
                        if not self.assets.exists(folder_id):
                            self.assets.insert(parent, 'end', iid=folder_id, text=folder,
                                               open=first_open or folder_id in opened, tags=('neutral',))
                        parent = folder_id
            kind = ('Архив' if f['archive_state'] else 'Письмо EML' if f['file_format'] == '.eml' else f['kind'] or '—')
            self.assets.insert(parent, 'end', iid=f['id'], text=f['name'], values=(kind, status),
                               open=f['id'] in opened or (first_open and bool(f['archive_state'])),
                               tags=(tone, 'alternate') if visible % 2 else (tone,),
                               image=self.file_icon(f))
            visible += 1
        if self.assets.exists(self.technical):
            self.assets.move(self.technical, '', 'end')
        self.cloud.delete(*self.cloud.get_children())
        for link in links:
            self.cloud.insert('', 'end', iid=str(link['id']), values=(
                link['domain'], (link['name'] or link['url']) + (
                    f" · {link['size']:,} Б".replace(',', ' ') if link['size'] is not None else ''),
                LINK_STATES[link['status']]),
                tags=({'pending': 'info', 'added': 'success', 'ignored': 'neutral'}[link['status']],))
        if links and not self.cloud_table.winfo_manager():
            self.cloud_table.pack(fill='both', expand=True)
        elif not links:
            self.cloud_table.pack_forget()
        self.notebook.tab(1, text=f'Облачные файлы ({len(links)})' if links else 'Облачные файлы')
        self.notebook.tab(0, text=f'Документы ({count})')
        if first_open:
            waiting = any(link['status'] == 'pending' for link in links)
            self.notebook.select(0 if count or any(f['archive_state'] for f in files) else 1 if waiting else 2)
        self.assets.selection_set([item for item in previous if self.assets.exists(item)])
        self.cloud.selection_set([item for item in previous_link if self.cloud.exists(item)])
        self.write(self.body, email['body'] or 'В письме нет текста.')
        lines = ['Выберите регион и отчётный год, чтобы проверить комплектность.']
        if coverage:
            accepted, expected, krs_count = coverage
            lines = []
            for direction in ('молочный', 'мясной'):
                lines.extend(('Молочный скот' if direction == 'молочный' else 'Мясной скот', ''))
                for (group, kind), found in expected.items():
                    if group != direction:
                        continue
                    pending = any(f['kind'] == kind and f['direction'] == direction and f['review'] == 'pending'
                                  for f in files)
                    state = 'Получен' if found else 'Требует проверки' if pending and found is not None else 'Наличие не подтверждено'
                    lines.append(f'{kind}  ·  {state}')
                lines.append('')
            lines += ['Приложения', '', f'КРС-8 и КРС-9 · {krs_count} сохранено. Полнота по хозяйствам неизвестна.',
                      'КРС-1, КРС-2, КРС-4 и КРС-11 · сдаются онлайн.', '']
            cover = any(f['kind'] == 'Сопроводительное письмо' for f in files)
            lines += [f"Сопроводительное письмо (необязательно) · {'Получено' if cover else 'Не обнаружено в письме'}"]
            if accepted:
                lines += ['', 'Принятые документы региона', '']
                lines += [f"{r['kind']} · {r['farm'] or r['direction'] or 'регион'} · {display_name(r['name'])}" for r in accepted]
        self.write(self.coverage, '\n'.join(lines))
        details = (f"Регион: {'подтверждён оператором' if email['region_confirmed'] else 'определяется автоматически'}\n"
                   f"Признаки: {email['region_evidence'] or '—'}\nОтправка: {email['sent'] or '—'}\n"
                   f"Дата сервера: {email['received'] or '—'}\n")
        self.write(self.history, details + '\n' + '\n\n'.join(
            f"{r['created']} UTC · {r['event']}\n{r['payload']}" for r in history))
        self.select_file()
        self.root.after_idle(self.fit_filenames)

    def select_file(self, _event=None):
        selected = self.selected_files()
        ids = {file['id'] for file in selected}
        for f in self.files.values():
            if self.is_document(f):
                self.assets.item(f['id'], image=self.file_icon(f, f['id'] in ids))
        self.assets.heading('#0', text='☑   Имя документа' if ids else '□   Имя документа')
        file = self.selected_file()
        self.file_info.configure(text=file['name'] if file else
                                 f'Выбрано документов · {len(selected)}' if selected else 'Выберите документ')
        self.update_actions()

    def selected_files(self):
        return [self.files[item] for item in self.assets.selection() if item in self.files] if self.current_email() else []

    def selected_file(self):
        selected = self.selected_files()
        return selected[0] if len(selected) == 1 else None

    def selected_link(self):
        ids = self.cloud.selection()
        return self.links.get(ids[0]) if ids and self.current_email() else None

    def changed(self, _=None):
        self.status.set('Изменения сохранены.')
        self.refresh()

    def edit_letter(self):
        email = self.headers.get(self.current_email())
        if self.pending or not email:
            return
        values = letter_form(self.root, email)
        if values and self.current_email() == email['id']:
            self.run(lambda reg: reg.update_email(email['id'], *values), self.changed)

    def edit_file(self):
        ident = self.current_email()
        files = [f for f in self.selected_files() if self.is_document(f) and f['state'] == 'stored']
        if self.pending or not files:
            return
        if len(files) > 1:
            files = [f for f in files if f['review'] == 'pending']
        if not files:
            return
        values = file_form(self.root, files)
        if not values or self.current_email() != ident:
            return
        if len(files) == 1:
            kind, direction, farm, qualifier, breed, farm_status = values
            self.run(lambda reg: reg.edit(files[0]['id'], kind, direction, farm, qualifier,
                                          breed=breed, farm_status=farm_status), self.changed)
        else:
            self.run(lambda reg: reg.batch_edit(ident, [f['id'] for f in files], *values),
                     lambda result: self.batch_done(files, result, 'Классификация сохранена'))

    def accept(self):
        ident = self.current_email()
        files = self.selected_files()
        if not files or self.pending:
            return
        if len(files) == 1:
            f = files[0]
            options, problem = document_actions(f, self.headers.get(ident))
            if 'accept' in options:
                self.run(lambda reg: reg.current_for(f['id']), lambda old: self.confirm_accept(f, old, ident))
            else:
                self.file_hint.set(problem)
            return
        documents = [f for f in files if self.is_document(f)]
        if not documents:
            return
        prompt = (f'Проверить и принять выбранные документы ({len(documents)})?\n\n'
                  'Приложение покажет, какие документы требуют уточнения. Действующие редакции сохранятся.')
        if messagebox.askyesno('Принять документы', prompt, parent=self.root) and self.current_email() == ident:
            self.run(lambda reg: reg.batch_accept(ident, [f['id'] for f in documents]),
                     lambda result: self.batch_done(documents, result, 'Приём завершён'))

    def batch_done(self, files, results, caption):
        problems = [f"{f['name']} — {results[f['id']]}" for f in files if results.get(f['id'])]
        summary = f'{caption} · выполнено {len(results) - len(problems)} из {len(results)}'
        self.status.set(summary)
        self.refresh()
        if problems:
            suffix = f'\n… ещё {len(problems) - 12}' if len(problems) > 12 else ''
            messagebox.showwarning(caption, summary + '\n\n' + '\n'.join(problems[:12]) + suffix, parent=self.root)

    def confirm_accept(self, f, old, email_id):
        if self.current_email() != email_id:
            return
        replace = old is not None and old['sha256'] != f['sha256']
        if replace and not messagebox.askyesno('Подтвердить замену', f"Действующий файл:\n{display_name(old['name'])}\n\n"
                                               f"Новая редакция:\n{f['name']}", parent=self.root):
            return
        if self.current_email() == email_id:
            self.run(lambda reg: reg.accept(f['id'], replace=replace, expected_current=old['id'] if replace else None),
                     self.changed)

    def retry(self):
        files = [f for f in self.selected_files() if f['state'] not in {'stored', 'hold'} or f['archive_state'] == 'issues']
        if files:
            def repeat(reg):
                results = {}
                for f in files:
                    try:
                        reg.retry_file(f['id'])
                        row = reg.file(f['id'])
                        results[f['id']] = row['archive_issue'] or row['issue']
                    except (ValueError, OSError) as exc:
                        results[f['id']] = str(exc)
                return results

            self.run(repeat, lambda result: self.batch_done(files, result, 'Обработка повторена'),
                     'Повторяем обработку', show_progress=True)

    def file_details(self):
        file = self.selected_file()
        if not file:
            return
        email = self.headers.get(self.current_email())
        modal = tk.Toplevel(self.root)
        modal.title('Подробности документа')
        modal.transient(self.root)
        frame = ttk.Frame(modal, padding=16)
        frame.pack(fill='both', expand=True)
        ttk.Label(frame, text=file['name'], style='Section.TLabel', wraplength=490).pack(anchor='w', pady=(0, 7))
        state, tone = file_state(file)
        problem = Register.review_problem(file, email) if self.is_document(file) and file['review'] == 'pending' else ''
        notes = [
            ('Тип', file['kind'] or ('Архив' if file['archive_state'] else 'Письмо EML' if file['file_format'] == '.eml' else 'Не определён')),
            ('Основание', file['evidence'] if self.is_document(file) else ''),
            ('Направление', file['direction']), ('Хозяйство', file['farm']), ('Порода', file['breed']),
            ('Статус хозяйства', file['farm_status']), ('Идентификатор', file['qualifier']),
            ('Сохранение', FILE_STATES[file['state']]),
            ('Требуется внимание', file['issue'] or file['archive_issue'] or problem),
        ]
        ttk.Label(frame, text=state, style=f'{tone}.Status.TLabel').pack(anchor='w', pady=(0, 5))
        for label, value in notes:
            if value:
                ttk.Label(frame, text=f'{label} · {value}', wraplength=490).pack(anchor='w', pady=(0, 4))
        technical = ttk.Frame(frame)
        path = str(Path(self.storage) / file['storage_path'])
        ttk.Label(technical, text=f"В письме · {file['relative_name']}\nПуть · {path}\nSHA-256 · {file['sha256']}", wraplength=490).pack(anchor='w', pady=6)
        tools = ttk.Frame(technical)
        tools.pack(fill='x')

        def copy_path():
            self.root.clipboard_clear()
            self.root.clipboard_append(path)

        ttk.Button(tools, text='Скопировать путь', command=copy_path).pack(side='left', padx=(0, 6))
        folder = ttk.Button(tools, text='Показать в папке', command=lambda: self.open_file(folder=True))
        folder.pack(side='left')
        if file['state'] != 'stored':
            folder.state(('disabled',))
        toggle = ttk.Button(frame, text='Технические данные', command=lambda:
                            technical.pack_forget() if technical.winfo_manager() else technical.pack(fill='x'))
        toggle.pack(anchor='w', pady=(5, 0))
        modal.bind('<Escape>', lambda _: modal.destroy())
        modal.grab_set()


    def add_files(self, linked=False):
        ident = self.current_email()
        if not ident or self.pending:
            return
        if linked:
            selected = self.selected_link()
            if not selected:
                return
            path = filedialog.askopenfilename(parent=self.root)
            link_id = selected['id']
            if path and selected['name'] and Path(path).name.casefold() != selected['name'].casefold():
                if not messagebox.askyesno('Уточнить связь', f"В письме: {selected['name']}\n"
                                           f"Выбран: {Path(path).name}\n\nСвязать их?", parent=self.root):
                    return
            paths = [path]
        else:
            paths = filedialog.askopenfilenames(parent=self.root)
            link_id = None
        paths = [path for path in paths if path]
        if paths and self.current_email() == ident:
            def add(reg):
                issues = []
                for index, path in enumerate(paths):
                    self.events.put(('progress', imap.ScanProgress('Добавляем файлы', index, len(paths)), None))
                    try:
                        fid = reg.add_manual(ident, Path(path), link_id)
                        row = reg.file(fid)
                        if problem := (row['issue'] or row['archive_issue']):
                            issues.append(f"{Path(path).name} — {problem}")
                    except (ValueError, OSError) as exc:
                        issues.append(f"{Path(path).name} — {exc}")
                return issues

            def added(issues):
                self.changed()
                if issues:
                    self.status.set(f'Добавление завершено · замечаний {len(issues)}')
                    messagebox.showwarning('Добавление файлов', '\n'.join(issues[:12]), parent=self.root)

            self.run(add, added, 'Сохраняем и распаковываем файлы', show_progress=True)

    def import_eml(self):
        paths = filedialog.askopenfilenames(parent=self.root, filetypes=[('Письмо EML', '*.eml')])
        if paths:
            period = self.profile.get('period', '')
            def ingest(reg):
                for index, path in enumerate(paths):
                    self.events.put(('progress', imap.ScanProgress('Импортируем письма', index, len(paths)), None))
                    reg.import_eml(Path(path), period)
            def done(_):
                self.status.set('Импорт завершён. Писем обработано: ' + str(len(paths)))
                self.refresh()
            self.run(ingest, done, 'Импортируем письма', show_progress=True)

    def ignore(self):
        link = self.selected_link()
        if link:
            reason = simpledialog.askstring('Закрыть ожидание', 'Причина', parent=self.root)
            if reason:
                self.run(lambda reg: reg.ignore_link(link['id'], reason), self.changed)

    def open_link(self):
        link = self.selected_link()
        if link and web_link(link['url']):
            if messagebox.askyesno('Внешняя ссылка', f"Открыть ссылку на {link['domain']} в браузере?",
                                   parent=self.root):
                webbrowser.open(link['url'])

    def open_file(self, folder=False):
        file = self.selected_file()
        if file:
            def checked(reg):
                reg.publish(file['id'])
                row = reg.file(file['id'])
                if row['state'] != 'stored':
                    raise ValueError('Файл недоступен или заблокирован')
                return reg.file_path(row), '' if folder else row['file_format']
            self.run(checked, self.launch_file)

    def launch_file(self, result):
        path, kind = result
        readable = kind == '.pdf'
        target = path if readable else path.parent
        label = 'Открыть файл во внешней программе?' if readable else 'Открыть папку хранения?'
        if messagebox.askyesno('Файл', label, parent=self.root):
            if os.name == 'nt':
                os.startfile(str(target))
            elif sys.platform == 'darwin':
                subprocess.Popen(['/usr/bin/open', str(target)])
            else:
                subprocess.Popen(['xdg-open', str(target)])

    def recovery(self):
        self.run(lambda reg: reg.recover(), self.changed, 'Сверяем хранилище и локальные копии', show_progress=True)

    def backup(self):
        self.run(lambda reg: reg.backup(reg.profile()['backup'] or None),
                 lambda path: self.status.set(f'Копия проверена: {path}'), 'Создаём резервную копию', show_progress=True)

    def settings(self, first=False):
        if self.profile and not self.pending and not self.scanning and not self.profile_dialog:
            self.profile_dialog = ProfileDialog(self, first=first)
            self.update_actions()

    def save_profile(self, dialog, values):
        login, host, port, folder, minutes, period, storage, backup = (
            values[key].strip() for key in ('login', 'host', 'port', 'folder', 'minutes', 'period', 'storage', 'backup')
        )
        password = values['password']
        remember = values['remember']
        if not host or not folder or (dialog.first or password) and not login:
            dialog.failed('Проверьте адрес почты, сервер и название почтовой папки.')
            return
        if not storage or not re_full_port(port) or not minutes.isascii() or not minutes.isdigit() or (
            period and (len(period) != 4 or not period.isascii() or not period.isdigit())
        ):
            dialog.failed('Проверьте папку хранения, порт, интервал и отчётный год.')
            return
        changes = {'login': login, 'host': host, 'port': int(port), 'folder': folder,
                   'descendants': values['descendants'], 'minutes': int(minutes), 'period': period, 'backup': backup}
        account_changed = any(changes[key] != self.profile[key] for key in ('login', 'host', 'port'))
        if (dialog.first or account_changed and login) and not password:
            dialog.failed('Введите пароль приложения для этого ящика.')
            return
        if remember and not password:
            dialog.failed('Введите пароль приложения, который нужно запомнить.')
            return

        def save(reg):
            if password:
                imap.check(changes, password)
            reg.save_profile(changes, storage)
            warning = ''
            if remember:
                try:
                    credential(changes, password)
                except Exception:
                    warning = 'Пароль сохранён до закрытия программы. Системное хранилище недоступно.'
            storage_issue = reg.storage_problem()
            return (reg.profile(), str(reg.storage), reg.inbox(), list(filter(None, (warning, storage_issue))),
                    not storage_issue, reg.last_mail_check())

        def saved(result):
            if password or account_changed:
                self.secret = password
            dialog.close()
            self.loaded(result)
            if not result[3]:
                self.status.set('Почта подключена. Теперь можно проверить письма.' if dialog.first else 'Настройки сохранены.')

        def failed(reason):
            lower = reason.casefold()
            if 'authenticationfailed' in lower or 'invalid credentials' in lower:
                reason = 'Яндекс отклонил вход. Проверьте адрес и пароль приложения, затем попробуйте ещё раз.'
            dialog.failed(reason)

        dialog.busy('Проверяем подключение…' if password else 'Сохраняем настройки…')
        if not self.run(save, saved, on_error=failed):
            dialog.failed('Дождитесь завершения текущей операции.')

    def sync(self, quiet=False, check_only=False):
        if self.pending or self.scanning or self.profile_dialog:
            return
        if not self.profile.get('login') or not self.profile.get('folder'):
            if not quiet:
                self.settings(first=True)
            return
        try:
            password = self.secret or credential(self.profile)
        except Exception:
            password = ''
        if not password and not quiet:
            password = simpledialog.askstring('Яндекс Почта', 'Пароль приложения', show='•', parent=self.root)
        if not password:
            return
        self.secret = password
        profile = dict(self.profile)
        if check_only:
            def test_connection(reg):
                selected = imap.check(profile, password)
                reg.verify_storage()
                return selected

            def checked(folders):
                self.mail_state = 'Почта подключена'
                self.storage_available = True
                self.status.set(f'Доступно папок: {len(folders)}. Хранилище доступно.')
                self.update_actions()

            self.run(test_connection, checked, 'Проверяем подключение и хранилище', show_progress=True)
            return

        self.scanning = True
        self.mail_state = 'Проверяем почту'
        self.render_progress(imap.ScanProgress('Подключаемся к почте'), scan=True)
        self.update_actions()
        self.scan_thread = threading.Thread(target=self.scan_mail, args=(profile, password), daemon=False)
        self.scan_thread.start()

    def scan_mail(self, profile, password):
        # The network thread yields the register after each message. A single worker owns
        # staging limits, the storage target and all database writes.
        def call(operation):
            if self.stop.is_set():
                raise RuntimeError('Проверка остановлена')
            result = Future()
            self.requests.put((operation, result))
            while not self.stop.is_set():
                try:
                    return result.result(timeout=.2)
                except TimeoutError:
                    if result.done():
                        return result.result()
            raise RuntimeError('Проверка остановлена')

        class Intake:
            def known_origins(self, prefix):
                return call(lambda reg: reg.known_origins(prefix))

            def ingest(self, raw, origin, **kwargs):
                return call(lambda reg: reg.ingest(raw, origin, **kwargs))

        def progress(value):
            self.events.put(('scan_progress', value, None))

        try:
            count, _, issues = imap.synchronize(profile, password, Intake(), progress, self.stop)
            result = count, issues, ''
        except Exception as exc:
            result = 0, [], str(exc)
        self.events.put(('scan_finished', result, None))

    def scan_finished(self, result):
        count, issues, error = result
        self.checked_at = datetime.now(MOSCOW).strftime('%d.%m, %H:%M')
        self.last_check.set(f'Последняя проверка · {self.checked_at} МСК')
        if error:
            self.mail_state = 'Ошибка подключения'
            self.status.set(f'Проверка прервана · {error}')
        else:
            self.mail_state = 'Почта подключена' if not issues else 'Почта · есть замечания'
            self.status.set(f'Проверка завершена · новых писем {count}' +
                            (f' · замечаний {len(issues)}' if issues else ''))
            if issues:
                messagebox.showwarning('Проверка почты', '\n'.join(issues[:15]), parent=self.root)
        self.update_actions()
        self.scan_dirty = True

    def tick(self):
        if self.closing:
            return
        import time
        minutes = self.profile.get('minutes', 0)
        now = time.monotonic()
        modal = self.profile_dialog or self.root.grab_current()
        if minutes and not self.pending and not self.scanning and not modal and now >= getattr(self, 'next_sync', 0):
            self.next_sync = now + minutes * 60
            self.sync(quiet=True)
        if not self.pending and not self.scanning and not modal and now >= getattr(self, 'next_backup', 0):
            self.next_backup = now + 3600
            self.run(lambda reg: reg.backup_today(), quiet=True)
        self.root.after(5000, self.tick)

    def close(self):
        if not self.closing:
            self.closing = True
            self.stop.set()
            self.status.set('Завершаю текущую операцию…')
            self.requests.put(None)



def document_actions(file, email):
    if not file:
        return (), 'Выберите файл, чтобы увидеть доступные действия.'
    if file['state'] == 'hold':
        return (), 'Файл заблокирован. Причина указана выше.'
    if file['state'] != 'stored' or file['archive_state'] == 'issues':
        return ('retry',), 'Обработку можно повторить. Подробности указаны выше.'
    if file['archive_state'] or file['source'] == 'original' or file['file_format'] == '.eml':
        return ('open',), 'Этот файл сохранён вместе с письмом.'
    if file['review'] == 'accepted':
        return ('open', 'edit'), 'Документ принят к учёту.'
    if file['review'] in {'previous', 'duplicate'}:
        return ('open', 'edit'), REVIEWS[file['review']]
    if problem := Register.review_problem(file, email):
        return ('edit', 'open'), problem
    return ('accept', 'edit', 'open'), 'Документ готов к приёму.'

def re_full_port(port):
    return port.isascii() and port.isdigit() and len(port) <= 5 and 1 <= int(port) <= 65535
