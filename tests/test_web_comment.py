import pytest

from jwu.web.safe import comment, text


HIDDEN = "[скрыты чувствительные данные]"


def test_comment_preview_preserves_text_before_late_match():
    prefix = "Проверить secret и token в документации.\n" * 100
    body = prefix + "client_secret: synthetic"
    assert text(body) == HIDDEN
    assert comment(body) == prefix[:3000] + "…"


@pytest.mark.parametrize("secret", [
    "Authorization:\nBearer\nsynthetic",
    "Cookie: session=synthetic; other=synthetic",
    'password="synthetic \\"value\\"\nsynthetic"',
    "access_token:\r\n  synthetic\r\n  synthetic",
    "token=synthetic\\\nsynthetic",
    "api_key: |\n  synthetic\n  synthetic",
    "пароль: synthetic with spaces",
    "BeArEr synthetic",
    "github_pat_synthetic\n  synthetic",
    "to\x00ken=synthetic",
    "-----BEGIN RSA PRIVATE KEY-----\nsynthetic\n-----END RSA PRIVATE KEY-----",
])
def test_comment_hides_complete_value(secret):
    assert comment("До\n" + secret + "\nПосле") == f"До\n{HIDDEN}\nПосле"


def test_comment_inline():
    body = 'До ghp_synthetic-one и https://user:synthetic@example.org/a token="synthetic" после'
    assert comment(body) == f"До {HIDDEN} и {HIDDEN}example.org/a {HIDDEN} после"


def test_comment_unfinished_key():
    assert comment("До\n-----BEGIN PRIVATE KEY-----\nsynthetic\nsynthetic") == "До\n" + HIDDEN


def test_plain_comment():
    assert comment(None) == ""
    assert comment("Обычный текст\nпро пароль и token.") == "Обычный текст\nпро пароль и token."
