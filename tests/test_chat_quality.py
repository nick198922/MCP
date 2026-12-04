"""scripts/chat_quality.py: code checks on the Telegram chat's answers (no network)."""

import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "scripts"))

import chat_quality as cq  # noqa: E402


def user(text, ts="2026-11-10T10:00:00Z", **kw):
    return json.dumps({"type": "user", "timestamp": ts, "message": {"content": text}, **kw})


def bot(text):
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "text", "text": text}]}})


def tool():
    return json.dumps({"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Read"}]}})


def test_pairs_each_owner_message_with_the_last_text_and_skips_non_owner_entries():
    lines = [
        user("Як справи з агентами?"),
        bot("Дивлюсь."),
        tool(),
        user("[Image: original 100x100]"),  # a Read's note, not the owner
        bot("Агенти працюють: 3 PR злито, " + "x" * 60),
        user("<task-notification>\n<task-id>a</task-id>"),
        bot("No response requested."),
        user("x", isMeta=True),
        "not json",
    ]
    items = cq.exchanges(lines)
    assert len(items) == 1 and items[0]["a"].startswith("Агенти працюють")


def test_flags_empty_answers_trailing_asks_and_the_owners_complaint():
    items = cq.exchanges(
        [
            user("Зроби звіт"),
            bot("Звіт готовий: " + "y" * 80 + "\n\nДодати нагадування в Telegram?"),
            user("Та я ж сказав зробити, а не питати"),
            tool(),
            user("Ok"),
            bot("Готово, ось результат: " + "z" * 80 + "\nЧи є в тебе ще питання щодо цього?"),
        ]
    )
    rows = cq.flags(items)
    assert [(r["empty"], r["asks"], r["complaint"]) for r in rows] == [
        (False, True, True),
        (True, False, False),
        (False, False, False),  # a question that is not a request for leave is fine
    ]


def test_report_rates_per_iso_week_and_main(tmp_path, capsys):
    (tmp_path / "s.jsonl").write_text(
        "\n".join([user("a", "2026-11-10T10:00:00Z"), bot("Робимо?"), user("b", "2026-11-17T10:00:00Z"), bot("w" * 70)]),
        encoding="utf-8",
    )
    assert cq.main(["--dir", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "2026-W46    1       100%       100%" in out and "2026-W47    1         0%         0%" in out
    assert cq.main(["--dir", str(tmp_path / "none")]) == 1
