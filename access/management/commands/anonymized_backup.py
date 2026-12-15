"""
Обезличенный бэкап БД: копия, которую можно отдавать и крутить как угодно.

    python manage.py anonymized_backup [--output backups/anon.dump] [--keep-temp]

1. pg_dump боевой базы | pg_restore во временную (боевая только читается).
2. Во временной — согласованная замена по access/anonymize.SPEC: организации, адреса, города, ФИО,
   логины, email, телефоны, IP, MAC, серийники и инв. номера; свободный текст и сырые ответы API затираются,
   пароли/токены/сессии удаляются.
3. Проверка: исходные значения (IP, MAC, серийники, организации, адреса, ФИО, email, логины) ищутся
   в полном SQL-дампе временной базы. Хоть одно найдено — файла нет, команда падает с отчётом.
4. pg_dump временной базы в итоговый файл, временная база удаляется.

Пользователю БД нужно право CREATEDB. По cron — скриптом рядом с обычным бэкапом, с --output .../<имя>.sql.gz.
Восстановление:
    createdb printer_anon && gunzip -c <файл>.sql.gz | psql -d printer_anon
    createdb printer_anon && pg_restore --no-owner -d printer_anon <файл>.dump
Пароли в копии непригодны: python manage.py createsuperuser, вход через /accounts/django-login/.
"""

import gzip
import os
import shutil
import subprocess
import time
from collections import Counter, defaultdict
from pathlib import Path

import psycopg
from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.utils import timezone

from access import anonymize


class Command(BaseCommand):
    help = "Делает обезличенный бэкап БД (организации, адреса, ФИО, email, IP, MAC, серийники заменены)"

    def add_arguments(self, parser):
        parser.add_argument(
            "--output",
            help="Итоговый файл: *.sql.gz — SQL+gzip, *.sql — SQL, иначе формат pg_restore "
            "(по умолчанию backups/anon_<база>_<время>.dump)",
        )
        parser.add_argument("--keep-temp", action="store_true", help="Не удалять временную базу (для разбора)")
        parser.add_argument("--pg-bin", default="", help="Каталог с pg_dump/pg_restore, если их нет в PATH")

    # ── помощники ──

    def say(self, text):
        self.stdout.write(f"[{timezone.localtime():%H:%M:%S}] {text}")
        self.stdout.flush()

    def _bin(self, name):
        path = os.path.join(self.pg_bin, name) if self.pg_bin else shutil.which(name)
        if not path or not os.path.exists(path):
            raise CommandError(f"{name} не найден — укажите --pg-bin")
        return path

    def _conn_args(self, dbname):
        return [
            "-h",
            self.db["HOST"] or "localhost",
            "-p",
            str(self.db["PORT"] or 5432),
            "-U",
            self.db["USER"],
            "-d",
            dbname,
        ]

    def _connect(self, dbname, autocommit=True):
        return psycopg.connect(
            host=self.db["HOST"] or "localhost",
            port=self.db["PORT"] or 5432,
            user=self.db["USER"],
            password=self.db["PASSWORD"] or None,
            dbname=dbname,
            autocommit=autocommit,
        )

    # ── шаги ──

    def handle(self, *args, **opts):
        missing, stale = anonymize.check_coverage()
        if missing or stale:
            raise CommandError(
                "access/anonymize.SPEC не совпадает с моделями.\n"
                + (f"Не описаны (решите: замена или keep): {', '.join(missing)}\n" if missing else "")
                + (f"Лишние записи: {', '.join(stale)}" if stale else "")
            )

        self.db = settings.DATABASES["default"]
        self.pg_bin = opts["pg_bin"]
        self.env = {**os.environ, "PGPASSWORD": self.db["PASSWORD"] or ""}
        source = self.db["NAME"]
        stamp = timezone.localtime().strftime("%Y%m%d_%H%M%S")
        temp_db = f"{source}_anon_{stamp}"[:63]
        output = Path(opts["output"] or Path(settings.BASE_DIR) / "backups" / f"anon_{source}_{stamp}.dump")
        output.parent.mkdir(parents=True, exist_ok=True)
        started = time.monotonic()

        admin = self._connect(source)
        self._drop_stale(admin, source)
        try:
            admin.execute(f'CREATE DATABASE "{temp_db}"')
        except psycopg.Error as e:
            raise CommandError(f"Не создать временную базу {temp_db} (нужно право CREATEDB): {e}")
        self.say(f"Временная база {temp_db}")

        ok = False
        try:
            self._copy(source, temp_db)
            needles = self._anonymize(temp_db)
            self._verify(temp_db, needles)
            self._dump(temp_db, output)
            ok = True
        finally:
            if opts["keep_temp"]:
                self.say(f"Временная база оставлена: {temp_db}")
            else:
                self._drop(admin, temp_db)
            admin.close()

        if ok:
            size = output.stat().st_size / 1024 / 1024
            self.say(f"Готово за {(time.monotonic() - started) / 60:.1f} мин: {output} ({size:.0f} МБ)")
            if str(output).endswith(".sql.gz"):
                restore = f"createdb printer_anon && gunzip -c {output} | psql -d printer_anon"
            elif str(output).endswith(".sql"):
                restore = f"createdb printer_anon && psql -d printer_anon -f {output}"
            else:
                restore = f"createdb printer_anon && pg_restore --no-owner -d printer_anon {output}"
            self.stdout.write(
                f"Восстановление: {restore}\n"
                "Пароли в копии непригодны: manage.py createsuperuser, вход через /accounts/django-login/"
            )

    def _drop(self, admin, name, attempts=6):
        """
        Без WITH (FORCE): он завершает и чужие процессы (autovacuum суперпользователя на только что
        переписанной базе), а у владельца приложения на это нет прав. Обычный DROP сам снимает autovacuum.
        Ошибка удаления не должна скрывать настоящую ошибку команды — только сообщаем.
        """
        for attempt in range(1, attempts + 1):
            try:
                admin.execute(f'DROP DATABASE IF EXISTS "{name}"')
                self.say(f"Временная база удалена: {name}")
                return True
            except psycopg.Error as e:
                if attempt == attempts:
                    self.stderr.write(
                        f"Не удалось удалить временную базу {name}: {e}\n"
                        f"Удалите вручную: sudo -u postgres psql -c 'DROP DATABASE \"{name}\";'"
                    )
                    return False
                time.sleep(5)  # ждём, пока отпустят подключения (pg_dump, autovacuum)

    def _drop_stale(self, admin, source):
        """Временные базы, оставшиеся от прошлых прерванных запусков."""
        rows = admin.execute(
            "SELECT datname FROM pg_database WHERE datname LIKE %s", [source.replace("_", "\\_") + "\\_anon\\_%"]
        ).fetchall()
        for (name,) in rows:
            self.say(f"Осталась от прошлого запуска: {name}")
            self._drop(admin, name, attempts=2)

    def _copy(self, source, temp_db):
        self.say(f"Копирую {source} во временную базу (pg_dump | pg_restore)…")
        t = time.monotonic()
        dump = subprocess.Popen(
            [self._bin("pg_dump"), "-Fc", "--no-owner", "--no-privileges", *self._conn_args(source)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        restore = subprocess.run(
            [self._bin("pg_restore"), "--no-owner", "--no-privileges", *self._conn_args(temp_db)],
            stdin=dump.stdout,
            capture_output=True,
            env=self.env,
        )
        dump.stdout.close()
        dump_err = dump.stderr.read().decode(errors="replace")
        if dump.wait() != 0:
            raise CommandError(f"pg_dump: {dump_err[-2000:]}")
        if restore.returncode != 0:
            raise CommandError(f"pg_restore: {restore.stderr.decode(errors='replace')[-2000:]}")
        self.say(f"  скопировано за {time.monotonic() - t:.0f} с")

    def _anonymize(self, temp_db):
        conn = self._connect(temp_db, autocommit=False)
        try:
            with conn.cursor() as cur:
                cur.execute(anonymize.SETUP_SQL)
                needles = anonymize.collect_needles(cur)
                self.say(f"Снято {len(needles)} исходных значений для проверки ({self._kinds(needles)})")
                for table in anonymize.TRUNCATE:
                    cur.execute(f'TRUNCATE "{table}" CASCADE')
                types = anonymize.column_types(cur)
                unique = anonymize.unique_columns(cur)
                reserved = anonymize.reserve_unique_values(cur, unique)
                self.say(f"Уникальных заменяемых столбцов {len(unique)}, исходных значений в резерве {reserved}")
                known_ready = False
                for phase, table, sql in anonymize.build_updates(types, unique):
                    if phase == 2 and not known_ready:
                        cur.execute(anonymize.KNOWN_SQL)
                        known_ready = True
                    t = time.monotonic()
                    try:
                        split = anonymize.split_unique_conflicts(cur, table, phase, types, unique)
                    except ValueError as e:
                        raise CommandError(str(e))
                    for where, n in Counter(split).items():
                        self.say(f"  {where}: {n} совпадающих значений разведено, чтобы не нарушить уникальность")
                    cur.execute(sql)
                    self.say(
                        f"  {'замена' if phase == 1 else 'текст '} {table}: {cur.rowcount} строк, {time.monotonic() - t:.1f} с"
                    )
                cur.execute("SELECT kind, count(*) FROM anon.map GROUP BY kind ORDER BY kind")
                self.say("Замен по видам: " + ", ".join(f"{k} {n}" for k, n in cur.fetchall()))
                # IP-замены попадают в 10.x — исходный 10.x того же вида не утечка, а совпадение
                cur.execute("SELECT DISTINCT host(ip_address) FROM inventory_printer")
                for (ip,) in cur.fetchall():
                    if needles.get(ip) == "IP":
                        needles.pop(ip)
                cur.execute("DROP SCHEMA anon CASCADE")
            conn.commit()
        except Exception:
            conn.rollback()
            raise
        finally:
            conn.close()
        return needles

    @staticmethod
    def _kinds(needles):
        return ", ".join(f"{k} {n}" for k, n in Counter(needles.values()).most_common())

    def _verify(self, temp_db, needles):
        """Полный дамп данных временной базы: исходных значений там быть не должно."""
        self.say("Проверяю, что исходные значения не остались в данных…")
        t = time.monotonic()
        scanner = anonymize.LeakScanner(needles)
        dump = subprocess.Popen(
            [self._bin("pg_dump"), "-Fp", "--data-only", "--no-owner", *self._conn_args(temp_db)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=self.env,
        )
        table, columns, tables, rows = None, [], 0, 0
        hits = defaultdict(Counter)
        examples = []
        for raw in dump.stdout:
            line = raw.decode("utf-8", errors="replace")
            if line.startswith("COPY "):
                table = line.split()[1].removeprefix("public.")
                columns = [c.strip().strip('"') for c in line.split("(", 1)[1].rsplit(")", 1)[0].split(",")]
                tables += 1
                continue
            if table is None:
                continue
            if line.startswith("\\."):
                table = None
                continue
            rows += 1
            if not scanner.find(line):
                continue
            # нашлось — уточняем столбец (COPY: значения через табуляцию в порядке заголовка)
            for column, value in zip(columns, line.rstrip("\n").split("\t")):
                for needle in scanner.find(value):
                    kind = needles[needle]
                    where = f"{table}.{column}"
                    hits[where][kind] += 1
                    if sum(1 for e in examples if e.startswith(where + ":")) < 3:
                        examples.append(f"{where}: {kind} «{needle}» в «{value[:120]}»")
        err = dump.stderr.read().decode(errors="replace")
        # Без этого оборванный дамп выглядел бы как «утечек нет»
        if dump.wait() != 0 or not tables:
            raise CommandError(f"Проверка не выполнена: pg_dump завершился с ошибкой. {err[-1000:]}")
        if hits:
            report = "; ".join(f"{t}: " + ", ".join(f"{k} {n}" for k, n in c.items()) for t, c in hits.items())
            raise CommandError(
                "В обезличенной копии остались исходные значения — файл не создан.\n"
                f"{report}\nПримеры:\n  " + "\n  ".join(examples[:60]) + "\nДобавьте столбцы в access/anonymize.SPEC."
            )
        self.say(f"  чисто: {tables} таблиц, {rows} строк, {time.monotonic() - t:.0f} с")

    def _dump(self, temp_db, output):
        """*.sql.gz — plain SQL + gzip (как обычный бэкап по cron), *.sql — plain, иначе формат pg_restore."""
        self.say(f"Пишу {output}…")
        name = str(output)
        if name.endswith(".sql.gz") or name.endswith(".sql"):
            dump = subprocess.Popen(
                [self._bin("pg_dump"), "-Fp", "--no-owner", "--no-privileges", *self._conn_args(temp_db)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=self.env,
            )
            opener = gzip.open if name.endswith(".gz") else open
            try:
                with opener(output, "wb") as out:
                    shutil.copyfileobj(dump.stdout, out, 1024 * 1024)
            finally:
                err = dump.stderr.read().decode(errors="replace")
                code = dump.wait()
            if code != 0:
                output.unlink(missing_ok=True)
                raise CommandError(f"pg_dump: {err[-2000:]}")
        else:
            res = subprocess.run(
                [self._bin("pg_dump"), "-Fc", "--no-owner", "--no-privileges", "-f", name, *self._conn_args(temp_db)],
                capture_output=True,
                env=self.env,
            )
            if res.returncode != 0:
                raise CommandError(f"pg_dump: {res.stderr.decode(errors='replace')[-2000:]}")
        os.chmod(output, 0o600)
