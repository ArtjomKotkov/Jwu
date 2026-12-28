import csv
import io
import itertools
import json

import pytest

from scripts import compare_metrics as metrics


def rows():
    for scenario, case, chat, cache, mode, repeat in itertools.product(
            metrics.SCENARIOS, ("simple", "complex"), *metrics.DIMENSIONS.values()):
        for index, variant in enumerate("ABC"):
            row = dict.fromkeys(metrics.COUNTERS, "0")
            row.update({"сценарий": scenario, "случай": case, "эталон": "private-reference",
                        "чат": chat, "кеш": cache, "исполнение": mode, "повтор": repeat,
                        "порядок": str((index - int(repeat) + 1) % 3 + 1), "вариант": variant,
                        "ревизия": "snapshot", "профиль": "fixed", "права": "read",
                        "Shell вход": "10", "Shell выход": ("90", "60", "95")[index],
                        "инструкции и схемы": "20", "новый контекст родителя": ("180", "150", "180")[index],
                        "новый контекст детей": "20", "дочитывания (в составе)": "10",
                        "качество": "ok", "причина остановки": ""})
            yield row


def analyze(data):
    stream = io.StringIO()
    writer = csv.DictWriter(stream, fieldnames=metrics.FIELDS)
    writer.writeheader()
    writer.writerows(data)
    stream.seek(0)
    return metrics.analyze(stream)


def test_full_grid_and_signed_ratios():
    report = analyze(rows())
    assert "private-reference" not in json.dumps(report)
    assert report["B/A"]["pairs"] == 288
    assert {k: v["pairs"] for k, v in report["B/A"]["cache"].items()} == {"холодный": 144, "тёплый": 144}
    totals = report["B/A"]["overall"]
    assert totals["Shell"]["saving"] == pytest.approx(.30)
    assert totals["контекст"]["saving"] == pytest.approx(.15)
    assert totals["контекст"]["base"] == 200
    assert totals["стоимость"]["saving"] is None
    assert report["C/B"]["overall"]["Shell"]["median_delta"] == -35
    assert report["C/A"]["overall"]["Shell"]["range_delta"] == [-5, -5]


def test_empty_design_does_not_estimate_savings():
    data = list(rows())
    for row in data:
        row.update(dict.fromkeys((*metrics.META, *metrics.COUNTERS, "качество"), ""))
    result = analyze(data)["B/A"]
    assert result["blocked"] == 288 and not result["pairs"] and result["overall"] is None


@pytest.mark.parametrize("change,field", [
    ({"стоимость": ""}, "incomplete"), ({"новый контекст детей": ""}, "incomplete"),
    ({"качество": ""}, "quality_unconfirmed"), ({"пропуски": "1"}, "quality_unconfirmed"),
    ({"причина остановки": "private-stop"}, "quality_unconfirmed"),
    ({"повторные согласования": "1"}, "quality_unconfirmed"), ({"права": "other"}, "blocked"),
])
def test_quality_and_completeness(change, field):
    data = list(rows())
    data[0].update(change)
    result = analyze(data)["B/A"]
    assert result[field] == 1 and result["overall"] is None
    assert "private-stop" not in json.dumps(result)
    if field == "incomplete":
        key = "стоимость" if "стоимость" in change else "контекст"
        assert result["scenarios"]["Разработка"]["metrics"][key] == {"missing": 1, "saving": None}


def test_pilot_duplicate_and_missing_pair():
    a, b, c = list(itertools.islice(rows(), 3))
    assert analyze([a, b])["B/A"]["overall"] is None
    assert analyze([a, c])["B/A"]["blocked"] == 1
    with pytest.raises(ValueError):
        analyze([a, a])


@pytest.mark.parametrize("change", [{"стоимость": "nan"}, {"время": "-1"}, {"Shell вход": "0.2"},
                                     {"дочитывания (в составе)": "201"}, {"чат": "private-chat"}])
def test_invalid_measurement(change):
    with pytest.raises(ValueError):
        analyze([next(rows()) | change])
