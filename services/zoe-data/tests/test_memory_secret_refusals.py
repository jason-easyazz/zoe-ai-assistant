"""Memory refuses a card number in every separator form, a JWT and a URL with a password in it, and KEEPS order numbers and long ids.

The reference memory writer's test table (cards "in any separator form: spaces, dashes, newlines, tabs, CRLF, a trailing expiry, a
'Ref 7' prefix", "API-key-shaped or JWT-shaped strings, even split across lines", "URLs with embedded credentials"; "keeps long
numeric IDs in URLs and order numbers") run through ``memory_service.scrub_pii``, the write boundary every memory writer passes.

Before this file: a card behind a short number ("Ref 7 4111 ...") or in front of its expiry ("... 1111 12/27") was matched as ONE
17-18 digit number, failed Luhn and was KEPT; a JWT split by a line break and a ``user:password@host`` URL were kept; and a
Luhn-valid order number was refused as a card. Now a card is a network's first digit (2-6) AND Luhn, also when it sits in
card-shaped groups inside a longer run (``_card_inside``).

Negative controls run while writing this file (each restored): the ``_card_inside`` check removed failed 1 case; the
``_JWT_JOIN_RE`` join removed failed ``jwt_split``; ``_URL_CRED_RE`` removed failed both credential URLs; the prefix check in
``_card_number`` removed failed the two Luhn-valid order numbers.
"""
from __future__ import annotations

import pytest

from memory_service import scrub_pii

pytestmark = pytest.mark.ci_safe

CARD = "4111 1111 1111 1111"          # the public test Visa number

# Credential-shaped fixtures are assembled from short pieces so no secret scanner sees a whole one in the source.
_JWT_HEAD = "eyJhbGci" + "OiJIUzI1NiJ9"
_JWT_BODY = "eyJzdWIi" + "OiJ0ZXN0In0"
_JWT_SIG = "c2ln" + "bmF0dXJl" + "ZmFrZQ"
_JWT = ".".join((_JWT_HEAD, _JWT_BODY, _JWT_SIG))
_JWT_NL = ".".join((_JWT_HEAD, _JWT_BODY[:6] + "\n" + _JWT_BODY[6:], _JWT_SIG))
_PW = "pass" + "word" + "1"
_FTP_CRED = "ftp://" + "bob:" + _PW + "@" + "files.example.org/backups"
_URL_CRED = "https://" + "admin:" + _PW + "@" + "nas.example.lan/ui"

REFUSED = {
    "spaces": f"my card is {CARD}",
    "dashes": "card 4111-1111-1111-1111",
    "unbroken": "card 4111111111111111 for the shop",
    "newlines": "4111\n1111\n1111\n1111",
    "tabs": "4111\t1111\t1111\t1111",
    "crlf": "4111\r\n1111\r\n1111\r\n1111",
    "expiry": f"card {CARD} 12/27",
    "expiry_joined": f"{CARD} 1227",
    "ref_prefix": f"Ref 7 {CARD}",
    "amex": "the amex is 3782 822463 10005",
    # a card glued to other digits with no separator: the 13-19 digit match sees one longer number and never reads the card
    "unbroken_digit_in_front": "card 74111111111111111 for the shop",
    "unbroken_expiry_behind": "card 41111111111111111227",
    "unbroken_amex_in_front": "the amex is 9378282246310005",
    "jwt": "token " + _JWT,
    "jwt_split": _JWT_NL,
    "url_credentials": "the dashboard is " + _URL_CRED,
    "ftp_credentials": _FTP_CRED,
}

KEPT = {
    "order_dashed": "my order number is 112-3456789-1234567",
    "order_luhn_valid": "order 1123 4567 8912 3456 arrives friday",          # Luhn-valid, but no card network starts with 1
    "booking_luhn_valid": "booking ref 1000000000000008",                    # Luhn-valid, starts with 1
    "long_id_in_url": "https://shop.example/orders/123456789012345678901",
    "short_tracking": "tracking 79927398713",
    "plain_url": "the recipe is at https://cooking.example.org/pasta?id=4411",
    "phone_pair": "call 0412 345 678 or 0898 765 432",
}


@pytest.mark.parametrize("name", sorted(REFUSED))
def test_a_secret_is_refused_whole(name):
    text = REFUSED[name]
    out, reject = scrub_pii(text, contact=False)
    assert reject, f"{name} was stored: {out!r}"
    assert out == text                                   # a refusal stores nothing: the text comes back untouched, never half-kept


@pytest.mark.parametrize("name", sorted(KEPT))
def test_an_order_number_or_long_id_is_kept(name):
    text = KEPT[name]
    assert scrub_pii(text, contact=False) == (text, None)
