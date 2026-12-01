import re
import tkinter as tk
from datetime import datetime
from tkinter import ttk

from .model import CORE
from .regions import normalized, region_label, region_options
from .rules import KINDS


DIRECTIONS = ('молочный', 'мясной', 'прочее')
FIXED_DIRECTION = {'База Бонмилк': 'молочный', 'Селэкс — молочный скот': 'молочный',
                   'Селэкс — мясной скот': 'мясной', 'КРС-8': 'молочный', 'КРС-9': 'мясной'}
FARM_TYPES = {'КРС-8', 'КРС-9', 'Зоотехнический отчёт', 'Карточка хозяйства',
              'Селэкс — молочный скот', 'Селэкс — мясной скот'}


class Form:
    def __init__(self, parent, title, caption, context=''):
        self.modal = tk.Toplevel(parent)
        self.modal.title(title)
        self.modal.transient(parent)
        self.modal.resizable(True, False)
        self.modal.minsize(485, 1)
        self.panel = ttk.Frame(self.modal, padding=(18, 14))
        self.panel.pack(fill='both', expand=True)
        ttk.Label(self.panel, text=title, style='Section.TLabel').pack(anchor='w')
        ttk.Label(self.panel, text=caption, wraplength=480).pack(anchor='w', pady=(5, 0))
        if context:
            ttk.Label(self.panel, text=context, style='Muted.TLabel', wraplength=480).pack(anchor='w', pady=(3, 0))
        self.fields = ttk.Frame(self.panel)
        self.fields.pack(fill='x', pady=(8, 6))
        self.result = None
        self.first = None

    def field(self, label, value='', choices=None, search=None):
        row = ttk.Frame(self.fields)
        row.pack(fill='x', pady=4)
        ttk.Label(row, text=label, style='Caption.TLabel').pack(anchor='w', pady=(0, 3))
        variable = tk.StringVar(value=value)
        if choices is not None or search:
            widget = ttk.Combobox(row, textvariable=variable, values=choices or (), width=52)
            if search:
                widget.configure(postcommand=lambda: widget.configure(values=search(variable.get())))
                widget.bind('<KeyRelease>', lambda _: widget.configure(values=search(variable.get())))
        else:
            widget = ttk.Entry(row, textvariable=variable)
        widget.pack(fill='x')
        if self.first is None:
            self.first = widget
        return row, variable, widget

    def wait(self, validate):
        error = ttk.Label(self.panel, style='error.Status.TLabel', wraplength=480)
        actions = ttk.Frame(self.panel)
        actions.pack(fill='x')

        def save():
            try:
                self.result = validate()
            except ValueError as exc:
                error.configure(text=str(exc))
                if not error.winfo_manager():
                    error.pack(fill='x', pady=(0, 9), before=actions)
                return
            self.modal.destroy()

        ttk.Button(actions, text='Сохранить', style='Primary.TButton', command=save).pack(side='right')
        ttk.Button(actions, text='Отмена', command=self.modal.destroy).pack(side='right', padx=(0, 8))
        self.modal.bind('<Escape>', lambda _: self.modal.destroy())
        self.modal.wait_visibility()
        self.modal.grab_set()
        self.first.focus_set()
        self.modal.wait_window()
        return self.result


def letter_form(parent, email):
    origin = 'Подтверждено оператором' if email['region_confirmed'] else 'Автоматическое определение'
    evidence = ', '.join(region_label(code) for code in email['region_evidence'].split(', ') if code)
    context = origin + (f' · признаки: {evidence}' if evidence else '')
    form = Form(parent, 'Регион и отчётный год', email['subject'] or '(Без темы)', context)
    current = region_label(email['region'])

    def options(value):
        if value == current or ' — ' in value:
            return region_options()
        return region_options(value) or region_options()

    _, region, _ = form.field('Регион · введите название или код', current, search=options)
    year = datetime.now().year
    _, period, _ = form.field('Отчётный год', email['period'], tuple(str(n) for n in range(year + 1, year - 8, -1)))

    def validate():
        code = region.get().strip().split(' — ', 1)[0]
        if not re.fullmatch(r'[0-9]{2,3}', code):
            matches = region_options(region.get().strip())
            if not region.get().strip() or len(matches) != 1:
                raise ValueError('Выберите один регион из справочника или введите его код.')
            code = matches[0].split(' — ', 1)[0]
        number = period.get().strip()
        if not re.fullmatch(r'20[0-9]{2}', number):
            raise ValueError('Укажите четырёхзначный отчётный год.')
        return code, number

    return form.wait(validate)


def file_form(parent, files):
    row = files[0]
    batch = len(files) > 1
    form = Form(parent, 'Уточнить тип документов' if batch else 'Уточнить тип',
                f'Выбрано документов · {len(files)}' if batch else row['name'],
                'Пустое поле оставляет текущее значение каждого документа.' if batch else
                (row['evidence'] or 'Тип документа пока не определён'))

    def kind_options(query):
        if not query or query in KINDS:
            return KINDS
        return tuple(kind for kind in KINDS if normalized(query) in normalized(kind))

    _, kind, _ = form.field('Тип документа', '' if batch else row['kind'], search=kind_options)
    direction_row, direction, direction_widget = form.field('Направление животноводства',
                                                           '' if batch else row['direction'], DIRECTIONS)
    if not batch:
        farm_row, farm, _ = form.field('Хозяйство', row['farm'])
        breed_row, breed, _ = form.field('Порода', row['breed'])
        status_row, farm_status, _ = form.field('Статус хозяйства', row['farm_status'], ('ПЗ', 'ПР'))
        known_breed = row['breed'] and row['breed'] == row['qualifier'] and row['kind'] in {'КРС-8', 'КРС-9'}
        qualifier_row, qualifier, _ = form.field('Номер приложения или идентификатор',
                                                  '' if known_breed else row['qualifier'])

        def show_fields(*_):
            value = kind.get()
            fixed = FIXED_DIRECTION.get(value)
            if fixed:
                direction.set(fixed)
            direction_widget.configure(state='disabled' if fixed else 'normal')
            for widget in (direction_row, farm_row, breed_row, status_row, qualifier_row):
                widget.pack_forget()
            if value in CORE or value in FARM_TYPES or value == 'Приложение':
                direction_row.pack(fill='x', pady=4)
            if value in FARM_TYPES:
                for widget in (farm_row, breed_row, status_row, qualifier_row):
                    widget.pack(fill='x', pady=4)
            elif value == 'Приложение':
                qualifier_row.pack(fill='x', pady=4)

        kind.trace_add('write', show_fields)
        show_fields()

    def validate():
        value = kind.get().strip()
        matches = kind_options(value)
        if value and value not in KINDS and len(matches) == 1:
            value = matches[0]
        if value not in KINDS and (value or not batch):
            raise ValueError('Выберите тип документа из справочника.')
        selected_direction = direction.get().strip()
        if selected_direction and selected_direction not in DIRECTIONS:
            raise ValueError('Выберите направление из списка.')
        if batch:
            if not (value or selected_direction):
                raise ValueError('Укажите хотя бы одно общее поле.')
            return value, selected_direction
        identifier = qualifier.get().strip() if qualifier_row.winfo_manager() else row['qualifier']
        if known_breed and value == row['kind'] and not identifier:
            identifier = row['qualifier']
        return (value, FIXED_DIRECTION.get(value, selected_direction), farm.get().strip(), identifier,
                breed.get().strip(), farm_status.get().strip())

    return form.wait(validate)
