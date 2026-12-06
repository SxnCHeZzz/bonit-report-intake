import argparse
from contextlib import closing
from pathlib import Path

from .model import Register
from .settings import default_data, process_lock, restore_db, saved_storage


def main():
    parser = argparse.ArgumentParser(description='Приём племенной отчётности')
    parser.add_argument('--data', type=Path, default=default_data(), help='Путь к локальному реестру')
    parser.add_argument('--storage', type=Path, help='Папка хранилища для первого запуска CLI')
    parser.add_argument('--import-eml', nargs='+', type=Path, help='Импортировать оригиналы писем без интерфейса')
    parser.add_argument('--verify', action='store_true', help='Сверить файлы и показать состояние')
    parser.add_argument('--restore-db', type=Path, help='Восстановить копию SQLite в отдельный пустой профиль')
    args = parser.parse_args()
    data = args.data.expanduser().resolve()
    with process_lock(data):
        if args.restore_db:
            if args.import_eml or args.storage:
                parser.error('--restore-db используется отдельно или вместе с --verify')
            print('Реестр восстановлен:', restore_db(args.restore_db, data))
            if not args.verify:
                return
        if args.import_eml or args.verify:
            storage = args.storage or saved_storage(data)
            with closing(Register(data, storage)) as register:
                for path in args.import_eml or ():
                    ident = register.import_eml(path)
                    row, files, links = register.detail(ident)
                    print(f"{row['subject']} | {row['region'] or '—'} / {row['period'] or '—'} | "
                          f"файлов: {len(files) - 1}, ссылок: {len(links)}")
                if args.verify:
                    register.recover()
                    for row in register.db.execute('SELECT state, COUNT(*) AS quantity FROM files GROUP BY state'):
                        print(row['state'], row['quantity'])
                    print('Писем в реестре:', len(register.inbox()))
            return

        import tkinter as tk
        from .imap import diagnostics
        from .ui import Main
        with diagnostics(data):
            app = tk.Tk()
            Main(app, data)
            app.mainloop()


if __name__ == '__main__':
    main()
