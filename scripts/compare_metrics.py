"""Сравнение обезличенных пар из measurements.csv. Только стандартная библиотека."""

import argparse
import csv
import json
import math
from collections import defaultdict
from statistics import mean, median


SCENARIOS = ("Разработка", "Ревью PR", "Возврат QA", "Падение сборки", "Дежурство", "Оркестрация")
DIMENSIONS = {
    "чат": ("новый", "продолженный"),
    "кеш": ("холодный", "тёплый"),
    "исполнение": ("один", "делегирование"),
    "повтор": ("1", "2", "3"),
}
META = ("ревизия", "профиль", "права")
COUNTERS = (
    "Shell вход", "Shell выход", "инструкции и схемы", "новый контекст родителя",
    "новый контекст детей", "дочитывания (в составе)", "пик окна", "вход без кеша",
    "чтение кеша", "запись кеша", "генерация", "стоимость", "время", "повторные согласования", "пропуски",
)
FIELDS = ("сценарий", "случай", "эталон", *DIMENSIONS, "порядок", "вариант", *META,
          *COUNTERS, "качество", "причина остановки")


def number(field, text):
    if not text:
        return None
    try:
        value = float(text) if field in ("стоимость", "время") else int(text)
        if value >= 0 and math.isfinite(value):
            return value
    except (ValueError, OverflowError):
        pass
    raise ValueError(f"Некорректное число: {field}")


def measurements(row):
    values = {field: number(field, row[field]) for field in COUNTERS}
    for name, left, right in (
        ("Shell", "Shell вход", "Shell выход"),
        ("контекст", "новый контекст родителя", "новый контекст детей"),
    ):
        a, b = values[left], values[right]
        values[name] = None if a is None or b is None else a + b
    for field in ("дочитывания (в составе)", "инструкции и схемы"):
        if None not in (values[field], values["контекст"]) and values[field] > values["контекст"]:
            raise ValueError("Часть контекста больше целого")
    quality = (row["качество"] == "ok" and not row["причина остановки"]
               and values["пропуски"] == values["повторные согласования"] == 0)
    return values, quality


def read_grid(stream):
    reader = csv.DictReader(stream, strict=True)
    if sorted(reader.fieldnames or []) != sorted(FIELDS):
        raise ValueError("Ожидается точная схема measurements.csv")
    grid = defaultdict(dict)
    references = {}
    for row in reader:
        if None in row or None in row.values():
            raise ValueError("Неверная длина строки")
        row = {k: v.strip() for k, v in row.items()}
        scenario, case, variant = row["сценарий"], row["случай"], row["вариант"]
        if (scenario not in SCENARIOS or not case or not row["эталон"] or variant not in tuple("ABC")
                or row["порядок"] not in DIMENSIONS["повтор"]
                or any(row[k] not in choices for k, choices in DIMENSIONS.items())):
            raise ValueError("Неверные координаты замера")
        if references.setdefault((scenario, case), row["эталон"]) != row["эталон"]:
            raise ValueError("Изменился эталон")
        group = grid[(scenario, case, *(row[k] for k in DIMENSIONS))]
        if variant in group or any(item[0] == row["порядок"] for item in group.values()):
            raise ValueError("Повтор варианта или порядка")
        group[variant] = (row["порядок"], tuple(row[k] for k in META), *measurements(row))
    return grid


def summary(pairs, field):
    values = [(a[field], b[field]) for a, b in pairs]
    missing = sum(None in pair for pair in values)
    if not values or missing:
        return {"missing": missing, "saving": None}
    base, candidate = (mean(column) for column in zip(*values))
    deltas = [a - b for a, b in values]
    return {"base": base, "candidate": candidate, "delta": base - candidate,
            "saving": 1 - candidate / base if base else None,
            "median_delta": median(deltas), "range_delta": [min(deltas), max(deltas)]}


def compare(grid, base, candidate):
    groups = defaultdict(list)
    by_cache = defaultdict(list)
    cases = defaultdict(set)
    profiles = set()
    orders = defaultdict(set)
    blocked = failed = incomplete = 0
    for key, group in grid.items():
        scenario, case = key[:2]
        cases[scenario].add(case)
        if base not in group or candidate not in group:
            blocked += 1
            continue
        order_a, meta_a, a, ok_a = group[base]
        order_b, meta_b, b, ok_b = group[candidate]
        if meta_a != meta_b or not all(meta_a):
            blocked += 1
            continue
        orders[key[:-1]].add(order_a < order_b)
        profiles.add(meta_a)
        groups[scenario].append((a, b))
        by_cache[key[3]].append((a, b))
        failed += int(not (ok_a and ok_b))
        incomplete += int(None in a.values() or None in b.values())

    def metrics(pairs):
        return {field: summary(pairs, field) for field in ("Shell", "контекст", *COUNTERS)}

    def breakdown(groups):
        return {k: {"pairs": len(group), "metrics": metrics(group)} for k, group in groups.items()}

    # По 48 пар на сценарий: равные веса и для сценариев, и для условий внутри них.
    full = (not blocked and len(profiles) == 1 and all(len(v) == 2 for v in orders.values())
            and all(len(cases[s]) == 2 and len(groups[s]) == 48 for s in SCENARIOS))
    pairs = [pair for group in groups.values() for pair in group]
    return {"pairs": len(pairs), "blocked": blocked, "quality_unconfirmed": failed,
            "incomplete": incomplete, "full_grid": full,
            "scenarios": breakdown(groups), "cache": breakdown(by_cache),
            "overall": metrics(pairs) if full and not failed and not incomplete else None}


def analyze(stream):
    grid = read_grid(stream)
    return {f"{b}/{a}": compare(grid, a, b) for a, b in ("AB", "BC", "AC")}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv")
    args = parser.parse_args()
    try:
        with open(args.csv, encoding="utf-8-sig", newline="") as source:
            print(json.dumps(analyze(source), ensure_ascii=False, indent=2, allow_nan=False))
    except (OSError, ValueError, csv.Error, OverflowError):
        parser.error("Не удалось прочитать замеры. Проверьте схему, пары и значения.")
