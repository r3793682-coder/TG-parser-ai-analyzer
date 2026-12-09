
"""График активности сообщений по часам (считает скрипт, без ИИ).

Запуск:
    python activity.py              # спросит ID
    python activity.py 123456789    # ID пользователя
    python activity.py database/123456789.txt

Время в файлах database/<id>.txt хранится в UTC, поэтому график тоже в UTC.
Строки старого формата (только дата, без времени) пропускаются.
"""

import re
import sys
from pathlib import Path

BASE_DIR = Path(__file__).resolve().parent
DB_DIR = BASE_DIR / "database"

# "... (08.12.2026 14:35) (группа: name)"  ->  группа 1 = час
TIME_RE = re.compile(r"\s\(\d{2}\.\d{2}\.\d{4} (\d{2}):\d{2}\)\s\(группа: .*\)$")

BAR_WIDTH = 30
QUIET_WINDOW = 6   # длина «тихого окна» в часах (обычно это ночной сон)


def hourly_counts(lines):
    """Список из 24 чисел: сколько сообщений в каждый час (UTC)."""
    counts = [0] * 24
    for line in lines:
        m = TIME_RE.search(line)
        if not m:
            continue
        hour = int(m.group(1))
        if 0 <= hour <= 23:
            counts[hour] += 1
    return counts


def quietest_window(counts, size=QUIET_WINDOW):
    """Начало и конец самого тихого окна из size подряд идущих часов (по кругу)."""
    def window_sum(start):
        return sum(counts[(start + k) % 24] for k in range(size))

    start = min(range(24), key=window_sum)
    return start, (start + size) % 24


def render_chart(counts):
    """Столбчатый график для терминала."""
    total = sum(counts)
    peak = max(counts) or 1
    rows = []
    for hour, c in enumerate(counts):
        bar = "█" * round(c / peak * BAR_WIDTH)
        pct = c / total * 100 if total else 0
        rows.append(f"{hour:02d}:00 {bar:<{BAR_WIDTH}} {c:>5} ({pct:4.1f}%)")
    return "\n".join(rows)


def ai_report(counts):
    """Компактная текстовая версия для отправки в ИИ (только числа, без дат и текстов)."""
    total = sum(counts)
    start, end = quietest_window(counts)
    rows = [
        f"{h:02d}:00-{h:02d}:59 — {c} ({c / total * 100:.1f}%)"
        for h, c in enumerate(counts)
    ]
    return (
        f"Время в UTC. Всего сообщений со временем: {total}.\n"
        + "\n".join(rows)
        + f"\nСамое тихое {QUIET_WINDOW}-часовое окно (UTC): {start:02d}:00–{end:02d}:00"
    )


def load_lines(path):
    all_lines = path.read_text(encoding="utf-8").splitlines()
    return [l for l in all_lines[2:] if l.strip()]   # первые 2 строки: ID и пустая


def pick_file():
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    arg = args[0] if args else input("ID пользователя (или путь к файлу): ").strip()

    path = DB_DIR / f"{arg}.txt" if arg.isdigit() else Path(arg)

    if not path.exists():
        print(f"[ERROR] Файл не найден: {path}")
        sys.exit(1)

    return path


def main():
    path = pick_file()
    lines = load_lines(path)
    counts = hourly_counts(lines)
    total = sum(counts)

    if total == 0:
        print("В файле нет сообщений со временем.")
        print("Соберите их заново обновлённым parser.py (время пишется только в новом формате).")
        return

    start, end = quietest_window(counts)
    peak_hour = counts.index(max(counts))

    text = (
        f"Активность по часам (UTC), сообщений со временем: {total} из {len(lines)}\n\n"
        f"{render_chart(counts)}\n\n"
        f"Пик: {peak_hour:02d}:00–{peak_hour:02d}:59 UTC\n"
        f"Самое тихое {QUIET_WINDOW}-часовое окно: {start:02d}:00–{end:02d}:00 UTC\n"
    )

    print()
    print(text)

    out_path = path.with_name(path.stem + "_activity.txt")
    out_path.write_text(text, encoding="utf-8")
    print(f"Сохранено: {out_path}")


if __name__ == "__main__":
    main()
