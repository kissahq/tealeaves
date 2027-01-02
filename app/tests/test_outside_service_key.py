"""A key for another service that speaks the OpenAI API, at an address that an admin typed (#8): how it is kept, that the door asks the
service itself and never the gateway, and the page. test_outside_service.py has the connection. Invented services and keys only.
Needs DATABASE_URL (see conftest.py)."""
import json
import os
import threading
import time
from html import unescape
from urllib.parse import quote

import httpx
import pytest

pytestmark = pytest.mark.skipif(not os.environ.get("DATABASE_URL"), reason="needs DATABASE_URL (Postgres)")

from conftest import goes_outside  # noqa: E402, F401
from cryptography.fernet import Fernet  # noqa: E402
from service_server import NAME, PUBLIC, Service, chat, says as says_it  # noqa: E402
from test_cov_outbound import MESSAGES, SCHEMA, _job  # noqa: E402
from test_outside_key import (KEY, KEY2, NOW, PAGE, Gateway, add, app_of, form, gateway, gateway_now, here, made, now, ready, says,  # noqa: E402, F401
                              send, text)
from test_sign_in import admin, app, client, secrets  # noqa: E402, F401 - fixtures

from tealeaves import config as cfg, db, model_test, models, outside_key, outside_service  # noqa: E402
from tealeaves.analysis import llm_jobs  # noqa: E402
from tealeaves.llm import LLM, LLMError, ModelServerDown, ModelTooSlow, OddAnswer, PromptTooLong, ServiceFailed, _estimate  # noqa: E402
from tealeaves.privacy import level, outbound  # noqa: E402

AT, MODEL, MINE = f"https://{NAME}/v1", "some-maker/a.model-1:free", "an-invented%key-for-tests-EEE5"


@pytest.fixture()
def service(here, tmp_path, monkeypatch):  # noqa: F811
    it = Service(tmp_path, monkeypatch)
    it.gateway = Gateway(monkeypatch)
    yield it
    it.close()
    assert it.gateway.asked == []  # whatever a test does


def join(conn, key=MINE, address=AT, model=MODEL):
    outside_key.save(conn, cfg.Config.load(conn), "service", model, key, address)
    conn.commit()


def approved(conn):
    outbound.approve_type(conn, "session_summary")
    conn.commit()


def typed(**more):
    return form(**{"choice": "service:other", "key": MINE, "address": AT, "theirs": MODEL, **more})


# ---------------------------------------------------------------- what is kept

def test_the_address_and_the_key_are_sealed_together(here, service):
    join(here)
    to = now(here)
    assert (to.kind, to.name, to.model, to.why, to.service) == ("page", NAME, MODEL, "", True)
    row = str(here.execute("SELECT * FROM outside_key").fetchone())
    assert MINE not in row and NAME not in row and outside_key.opened(here) == (MINE, AT)
    sealed = here.execute("SELECT key_enc FROM outside_key").fetchone()[0]
    for change in ("provider = 'openai'", "provider = 'anthropic'", "grant_no = grant_no + 1"):
        here.execute(f"UPDATE outside_key SET {change}")  # nosec: fixed words
        assert outside_key.opened(here) is None and "can't be read" in now(here).why
        here.rollback()
    add(here, "openai")  # and what was sealed for a service is no key for a provider, nor the other way round
    theirs = here.execute("SELECT key_enc FROM outside_key").fetchone()[0]
    here.execute("UPDATE outside_key SET key_enc = %s", (sealed,))
    assert outside_key.read(here) is None
    here.execute("UPDATE outside_key SET key_enc = %s, provider = 'service'", (theirs,))
    assert outside_key.read(here) is None


def test_a_version_from_before_cant_read_it(here, service, secrets):  # noqa: F811
    """It knows two providers, and takes what is under "key" for whichever the row names."""
    join(here)
    held = json.loads(Fernet((secrets / "sealing.key").read_bytes()).decrypt(here.execute("SELECT key_enc FROM outside_key").fetchone()[0].encode()))
    assert "key" not in held and held["provider"] not in outside_key.PROVIDERS


def test_another_address_is_another_provider(here, service):
    join(here)
    for other in (AT + "/other", f"https://{NAME}:8443/v1", "https://other.example.com/v1"):
        with pytest.raises(outside_key.Invalid, match="Enter the key from "):
            join(here, key="", address=other)
        here.rollback()
        approved(here)
        was = now(here).mark
        join(here, address=other)
        assert now(here).mark != was and outbound.approved_types(here) == []
        join(here)
    approved(here)
    was = now(here).mark
    join(here, key="", model="another-model")
    join(here, key=MINE + "2", address=AT + "/")
    assert now(here).mark == was and outbound.approved_types(here) == ["session_summary"] and outside_key.opened(here) == (MINE + "2", AT)
    add(here, "openai")
    assert outbound.approved_types(here) == [] and not now(here).service


@pytest.mark.parametrize("address, found, why", [
    ("https://192.168.1.5/v1", None, "LLM_READER"), (AT, ["192.168.1.5"], "LLM_READER"), (AT, [PUBLIC, "fd00::1"], "LLM_READER"), (AT, [], "can't be looked up"),
    ("http://api.example.com", None, "https://"), ("", None, "https://")])
def test_an_address_is_checked_when_it_is_saved(here, service, address, found, why):
    service.found = [PUBLIC] if found is None else found
    with pytest.raises(outside_key.Invalid, match=why):
        join(here, address=address)
    here.rollback()
    assert outside_key.kept(here) is None and service.connected == []


def test_what_else_isnt_kept(here, service, monkeypatch):
    for model in ("", "a model", "-x", "a" * 101):
        with pytest.raises(outside_key.Invalid, match="model's name"):
            join(here, model=model)
    gateway(here, given=None)
    with pytest.raises(outside_key.Invalid, match="hasn't said yet"):
        join(here)
    gateway(here, given="yes")
    with pytest.raises(outside_key.Invalid, match="server's environment"):
        join(here)
    gateway(here)
    join(here)
    monkeypatch.setattr(outside_service, "parse", lambda typed: (_ for _ in ()).throw(outside_service.BadAddress("x")))  # by later rules
    assert outside_key.service(here) is None and "can't be read" in now(here).why


# ---------------------------------------------------------------- the door

def test_the_door_asks_the_service_itself(here, service):
    join(here)
    with pytest.raises(outbound.HeldForApproval):
        send(here, made(here))
    here.commit()
    assert service.connected == []
    approved(here)
    NOW["asked"] = 0
    assert send(here, made(here)) == {"summary": "fine"}
    ((headers, body),) = service.asked
    assert headers["authorization"] == f"Bearer {MINE}" and headers["host"] == NAME
    assert body["model"] == MODEL and set(body) == {"model", "messages", "temperature", "response_format"}
    assert NOW["asked"] == 0 and len(service.looked_up) == 2  # when it was saved, and for this request
    assert here.execute("SELECT provider FROM outbound_log").fetchall() == [(NAME,)]
    assert here.execute("SELECT route, model, prompt_tokens FROM llm_usage").fetchall() == [("outside", f"outside-service/{NAME}/{MODEL}", 10)]


def test_env_wins_over_a_service(here, service, monkeypatch):
    join(here)
    approved(here)
    clean = made(here)
    gateway(here, given=None)
    assert now(here).kind == "unknown" and now(here).name == NAME
    with pytest.raises(outbound.GateShut, match="hasn't said"):
        send(here, clean)
    here.rollback()
    gateway(here, given="yes")
    with pytest.raises(outbound.GateShut, match="was changed"):
        send(here, clean)
    assert service.connected == []


def test_a_name_that_leads_home_later_gets_nothing(here, service):
    join(here)
    approved(here)
    service.found = ["10.0.0.5"]
    with pytest.raises(ServiceFailed, match="nothing was sent, because .* isn't public"):
        send(here, made(here))
    assert service.connected == []


@pytest.mark.parametrize("change", ["remove", "another"])
def test_a_change_before_the_second_question_stops_it(here, service, change):
    join(here)
    approved(here)

    def answer(s):
        with db.connect() as other:
            c = cfg.Config.load(other)
            if change == "remove":
                outside_key.remove(other, c)
            else:
                outside_key.save(other, c, "service", MODEL, MINE, "https://other.example.com/v1")
            other.commit()
        s.sendall(chat("no json"))
    service.answers = [answer]
    with pytest.raises(outbound.GateShut):
        send(here, made(here))
    assert len(service.asked) == 1


@pytest.mark.parametrize("answer, error, said", [
    (says_it({"error": f"no: {MINE}"}, 401), ServiceFailed, "refused the key (service said 401)"), (says_it(b"x", 422), ServiceFailed, "refused the request (service said 422)"),
    (says_it(b"SECRET", 503), ServiceFailed, "(service said 503)"),
    (says_it(b"context size n_prompt_tokens " + b"9" * 5000 + b" n_ctx 5", 400), PromptTooLong, "longer than the model's window"),
    (says_it(b"SECRET context length 9999", 400), PromptTooLong, "longer than the model's window, so the service refused it"),
    (says_it({}, 307, [("Location", "https://SECRET.example.com")]), ServiceFailed, f"{NAME} sent the request on"),
    (says_it([]), OddAnswer, ""), (says_it(b"[" * 200_000), OddAnswer, ""), (says_it(b"SECRET"), OddAnswer, ""), (says_it({"choices": [{"message": {"content": 5}}]}), OddAnswer, "")])
def test_an_error_is_asked_once_and_told_in_our_words(here, service, answer, error, said):
    join(here)
    approved(here)
    service.answers = [answer] * 3
    with pytest.raises(error) as e:
        send(here, made(here))
    assert said in str(e.value) and "SECRET" not in str(e.value) and "9999" not in str(e.value) and MINE[:8] not in str(e.value) and len(service.asked) == 1


def test_a_service_that_is_too_slow(here, service):
    join(here)
    approved(here)
    c, service.answers = cfg.Config.load(here), [lambda s: threading.Event().wait(1)]  # the gateway of the tests takes time.sleep away
    llm = LLM(c, here)
    llm.timeout = 0.3
    with pytest.raises(ModelTooSlow, match="in time"):
        outbound.send_to_outside(here, c, llm, _job(here), "session_summary", made(here), MESSAGES, SCHEMA, [])
    assert len(service.asked) == 1


def test_the_key_is_taken_out_and_odd_answers_end(here, service):
    join(here)
    approved(here)
    service.answers = [chat({"summary": f"it is {MINE} {quote(MINE, safe='')}"})]
    assert send(here, made(here)) == {"summary": "it is [key] [key]"}
    for odd in ('{"summary": ' + "[" * 100_000, '{"summary": ' + "9" * 5000 + "}"):
        service.answers = [chat(odd)] * 2
        with pytest.raises(Exception, match="output did not match schema"):
            send(here, made(here))


def test_a_service_that_doesnt_count_still_fills_the_budget(here, service):
    join(here)
    approved(here)
    service.answers = [chat({"summary": "fine"}, usage=False)]
    send(here, made(here))
    first = outbound.month_tokens(here)
    service.answers = [says_it({"choices": [], "usage": {"prompt_tokens": 0}})]
    with pytest.raises(OddAnswer):
        send(here, made(here))
    service.answers = [says_it(b"no json")]
    with pytest.raises(OddAnswer):
        send(here, made(here))
    assert first > 10 and outbound.month_tokens(here) > 2 * first - 50


def test_what_a_job_says_of_it():
    assert llm_jobs._kind(ServiceFailed("x", status=500)) == "the outside service answered 500"
    assert llm_jobs._kind(ServiceFailed("x")) == "the model gave no usable answer"


# ---------------------------------------------------------------- what changes while it connects

def _off(conn, c):
    cfg.set_ui_setting(conn, "analysis.outside.enabled", False)


CHANGES = {
    "remove": outside_key.remove, "off": _off,
    "another address": lambda conn, c: outside_key.save(conn, c, "service", MODEL, MINE, "https://other.example.com/v1"),
    "another model": lambda conn, c: outside_key.save(conn, c, "service", "another-model", "", AT),
    "another key": lambda conn, c: outside_key.save(conn, c, "service", MODEL, MINE + "2", AT),
    "another level": lambda conn, c: level.choose(conn, "outside", "careful"),
    "forgotten": lambda conn, c: conn.execute("UPDATE persons SET excluded = true"),
    "deleted": lambda conn, c: conn.execute("DELETE FROM sessions")}


@pytest.mark.parametrize("when", ["look-up", "connection", "handshake"])
@pytest.mark.parametrize("change", CHANGES)
def test_a_change_while_it_connects_stops_it(here, service, monkeypatch, when, change):
    join(here)
    approved(here)
    chat_id = here.execute("INSERT INTO chats (platform, platform_chat_id, kind, title) VALUES ('telegram', '1', 'direct', 'An invented chat') RETURNING id").fetchone()[0]
    person = here.execute("INSERT INTO persons (display_name) VALUES ('Person A') RETURNING id").fetchone()[0]
    message = here.execute("""INSERT INTO messages (chat_id, platform_message_id, sent_at, is_me, body)
                              VALUES (%s, '1', now(), true, 'A climb?') RETURNING id""", (chat_id,)).fetchone()[0]
    session = here.execute("""INSERT INTO sessions (chat_id, started_at, ended_at, first_message_id, last_message_id, message_count, gap_hours, content_hash)
                              VALUES (%s, now(), now(), %s, %s, 1, 6, 'x') RETURNING id""", (chat_id, message, message)).fetchone()[0]
    here.commit()
    if change == "another level":
        level.choose(here, "outside", "own_decision")
        outbound.approve_type(here, "session_summary", level.OWN_DECISION)
    clean, job, done = made(here), _job(here), []
    here.commit()

    def now_it_changes():
        if done:
            return
        done.append(1)
        with db.connect() as other:
            other.execute("SET lock_timeout = '2s'")  # nothing is locked while the service takes its time
            CHANGES[change](other, cfg.Config.load(other))
            other.commit()

    def after(real):
        def call(*args):
            got = real(*args)
            now_it_changes()
            return got
        return call
    if when == "handshake":
        service.tls.sni_callback = lambda *args: now_it_changes()
    else:
        name = "_look_up" if when == "look-up" else "_connect"
        monkeypatch.setattr(outside_service, name, after(getattr(outside_service, name)))
    c = cfg.Config.load(here)
    with pytest.raises((outbound.GateShut, outbound.NotAllowed, outbound.SourceGone)):
        outbound.send_to_outside(here, c, LLM(c, here), job, "session_summary", clean, MESSAGES, SCHEMA, [person], [session])
    here.rollback()
    assert done and service.asked == [] and outbound.month_tokens(here) == 0


@pytest.mark.parametrize("when", ["look-up", "connection", "handshake"])
def test_a_question_that_is_deleted_while_it_connects(here, service, monkeypatch, when):
    join(here)
    approved(here)
    there = [True]
    name = "_look_up" if when == "look-up" else "_connect"
    real = getattr(outside_service, name)

    def deleted(*args):
        there.clear()
        return real(*args)
    if when == "handshake":
        service.tls.sni_callback = lambda *args: there.clear()
    else:
        monkeypatch.setattr(outside_service, name, deleted)
    c = cfg.Config.load(here)
    with pytest.raises(outbound.SourceGone):
        outbound.send_to_outside(here, c, LLM(c, here), _job(here), "session_summary", made(here), MESSAGES, SCHEMA, [], wanted=lambda: bool(there))
    assert not there and service.asked == []


# ---------------------------------------------------------------- the budget

QUESTION = _estimate(MESSAGES)


@pytest.mark.parametrize("answer", [says_it({}, 302), says_it({}, 500), says_it({}, 401), says_it(b"context length", 400), lambda s: None, b"odd\r\n\r\n",
                                    says_it(b"x", headers=[("Content-Encoding", "gzip")]), lambda s: threading.Event().wait(1)])
def test_a_request_that_failed_counts_once(here, service, answer):
    join(here)
    approved(here)
    c, service.answers = cfg.Config.load(here), [answer]
    llm = LLM(c, here)
    llm.timeout = 0.5
    with pytest.raises((ServiceFailed, ModelTooSlow, PromptTooLong)):
        outbound.send_to_outside(here, c, llm, _job(here), "session_summary", made(here), MESSAGES, SCHEMA, [])
    here.rollback()  # as the worker does
    assert outbound.month_tokens(here) == QUESTION > 0 and here.execute("SELECT valid FROM llm_usage").fetchall() == [(False,)]


def test_what_wasnt_sent_doesnt_count(here, service):
    join(here)
    approved(here)
    service.shows("other.example.com")
    with pytest.raises(ServiceFailed):
        send(here, made(here))
    service.found = ["10.0.0.1"]
    with pytest.raises(ServiceFailed):
        send(here, made(here))
    assert outbound.month_tokens(here) == 0


@pytest.mark.parametrize("answers, tries", [
    ([(401, "x")], 1), ([(503, "x")] * 3, 3), ([httpx.ReadTimeout("x")], 1), ([httpx.ReadError("x")] * 3, 3), ([httpx.ConnectError("x")] * 3, 0), ([(200, "zz")], 1)])
def test_the_same_through_the_gateway(here, monkeypatch, answers, tries):
    clean, _gw = ready(here), Gateway(monkeypatch, *answers)
    with pytest.raises(LLMError):
        send(here, clean)
    here.rollback()
    assert QUESTION * tries <= outbound.month_tokens(here) <= QUESTION * tries + 5


def test_a_try_that_failed_before_one_that_didnt(here, monkeypatch):
    clean, _gw = ready(here), Gateway(monkeypatch, (503, "x"), {"summary": "fine"})
    send(here, clean)
    assert outbound.month_tokens(here) == QUESTION + 15


@pytest.mark.parametrize("way", ["service", "gateway"])
def test_the_second_question_has_to_fit_in_the_budget(here, service, monkeypatch, way):
    join(here) if way == "service" else add(here)
    approved(here)
    c = cfg.Config.load(here)
    small = cfg.Config(cfg._deep_merge(c.data, {"analysis": {"outside": {"monthly_token_budget": 5000}}}))
    wrong = {"choices": [{"message": {"content": "no json"}}], "usage": {"prompt_tokens": 10, "completion_tokens": 4990}}
    service.answers, service.gateway = [says_it(wrong)], Gateway(monkeypatch, (200, json.dumps(wrong)))
    with pytest.raises(outbound.OverBudget):
        outbound.send_to_outside(here, small, LLM(small, here), _job(here), "session_summary", made(here), MESSAGES, SCHEMA, [])
    here.rollback()
    assert len(service.asked) + len(service.gateway.asked) == 1 and outbound.month_tokens(here) == 5000  # and the first one counts
    service.gateway.asked.clear()


def test_a_long_wrong_answer_isnt_sent_back(here, service):
    join(here)
    approved(here)
    service.answers = [chat("y" * 30_000), chat({"summary": "fine"}), chat("short"), chat({"summary": "fine"})]
    for _ in range(2):
        assert send(here, made(here)) == {"summary": "fine"}
    sizes = [len(json.dumps(body)) for _, body in service.asked]
    assert sizes[1] < sizes[0] + 1000 and "did not match" in service.asked[1][1]["messages"][-1]["content"]
    assert service.asked[3][1]["messages"][-2] == {"role": "assistant", "content": "short"}


def test_an_answer_without_a_count_in_chinese(here, service):
    join(here)
    approved(here)
    answer = {"choices": [{"message": {"content": json.dumps({"summary": "\u6e56" * 900}, ensure_ascii=False)}}]}
    service.answers = [says_it(json.dumps(answer, ensure_ascii=False).encode())]
    send(here, made(here))
    assert here.execute("SELECT completion_tokens FROM llm_usage").fetchone()[0] >= 900


@pytest.mark.parametrize("way", ["service", "gateway"])
@pytest.mark.parametrize("where", ["in the text", "around it"])
def test_a_key_written_with_u_signs_is_taken_out(here, service, monkeypatch, way, where):
    key = MINE if way == "service" else KEY
    signs = "".join(f"\\u{ord(ch):04x}" for ch in key)
    inner = json.dumps({"summary": "k X", "X": ["X", 5]})
    said = json.dumps({"choices": [{"message": {"content": inner.replace("X", signs)}}]}) if where == "in the text" else \
        json.dumps({"choices": [{"message": {"content": inner}}]}).replace("X", signs)
    join(here) if way == "service" else add(here)
    approved(here)
    service.answers, service.gateway = [says_it(said.encode())], Gateway(monkeypatch, (200, said))
    assert send(here, made(here)) == {"summary": "k [key]", "[key]": ["[key]", 5]}
    service.gateway.asked.clear()


def test_a_wrong_answer_goes_back_without_the_key(here, service):
    join(here)
    approved(here)
    signs = "".join(f"\\u{ord(ch):04x}" for ch in MINE)
    service.answers = [says_it(json.dumps({"choices": [{"message": {"content": "no json: X"}}]}).replace("X", signs).encode())]
    send(here, made(here))
    assert service.asked[1][1]["messages"][-2]["content"] == "no json: [key]"


def test_a_key_is_taken_out_of_a_huge_answer_quickly():
    key = "".join(f"{n:03d}x-" for n in range(80))
    assert len(key) == 400
    for filler in ([1] * 1_800_000, ["abcdefgh"] * 250_000, ["ab cd " * 600_000]):
        data, t0 = {"summary": key[:12], "x": filler}, time.process_time()
        assert outside_key.without_in(data, key) == {"summary": "[key]", "x": filler}
        assert time.process_time() - t0 < 30  # some 1 s here, and up to 10 on a busy machine of GitHub's with coverage on


def test_a_key_that_is_a_number_is_taken_out_too():
    assert outside_key.without_in({"a": 1234567890123456, "b": 1.5, "c": None, "d": True}, "1234567890123456") == {"a": "[key]", "b": 1.5, "c": None, "d": True}


# ---------------------------------------------------------------- the test, and the pages

def test_the_test_sends_one_invented_sentence(here, service):
    join(here)
    service.answers = [chat({"ok": True})]
    got = model_test.run(here, cfg.Config.load(here), "outside")
    assert got["ok"] and f"{NAME} accepted the key" in got["steps"][-1]["text"]
    ((_, body),) = service.asked
    assert model_test.SAID in body["messages"][0]["content"] and len(body["messages"]) == 1
    role = next(r for r in models.roles(here, cfg.Config.load(here)) if r.id == "outside")
    assert role.where == f"{NAME}, with the key added in Settings" and role.last
    for answer, said in ((says_it({}, 302), f"{NAME} sent the request on to another address, which isn't followed."), (says_it({}, 401), f"{NAME} refused the key (401)"),
                         (lambda s: None, f"{NAME} ended the connection"), (says_it({}, 500), "had an error (500)")):
        service.asked.clear()
        service.answers = [answer] * 3
        got = model_test.run(here, cfg.Config.load(here), "outside")
        assert not got["ok"] and said in got["steps"][-1]["text"] and len(service.asked) == 1
    join(here, address="https://other.example.com/v1")  # what the one before did says nothing about this one
    assert next(r for r in models.roles(here, cfg.Config.load(here)) if r.id == "outside").last is None
    service.found = ["127.0.0.1"]
    assert "Nothing was sent, because" in model_test.run(here, cfg.Config.load(here), "outside")["steps"][-1]["text"]


def test_the_page(here, service, secrets):  # noqa: F811
    a = admin(app_of())
    assert "Another service" in text(a, PAGE)
    for wrong, said in (({"password": "no"}, "password isn't right"), ({"address": "https://192.168.1.5/v1"}, "LLM_READER"), ({"key": ""}, f"Enter the key from {NAME}"),
                        ({"theirs": ""}, "Enter the model's name"), ({"theirs": MINE}, "in another field too"), ({"choice": ""}, "Choose a model"),
                        ({"address": AT + "/" + "k" * 20, "key": "k" * 20}, "in another field too"), ({"choice": "openai:gpt-6.2-sol"}, "choose Another service")):
        r = a.post(PAGE, data=typed(**wrong))
        page = unescape(r.text)
        assert r.status_code == 400 and said in page and MINE not in page and "k" * 20 not in page, wrong
    here.rollback()
    assert outside_key.kept(here) is None
    assert "Saving sends nothing, but looks a service's name up." in page
    page = unescape(a.post(PAGE, data=typed(password="no")).text)  # what was typed stays in the form
    assert f'value="{AT}"' in page and f'value="{MODEL}"' in page and 'value="service:other" checked' in page
    to = a.post(PAGE, data=typed()).headers["location"]
    assert f"Saved.+{NAME}+is+the+outside+model" in to
    assert f"Saved+for+{NAME}" in a.post(PAGE, data=typed(key="")).headers["location"]
    page = text(a, PAGE)
    assert f"{NAME}, {MODEL}. Key ending in <code>EEE5</code>" in page and f'value="{AT}"' in page and 'value="service:other" checked' in page
    assert f"{NAME}, {MODEL}" in text(a, "/settings/models") and MINE not in page
    assert "asks+for+your+OK+again" in a.post(PAGE, data=typed(address=AT + "/b")).headers["location"]
    assert "msg=Saved" in a.post(PAGE, data=form("openai:gpt-6.2-sol", KEY2, address=AT + "/b")).headers["location"]  # as the form still has it
    a.post(PAGE, data=typed())
    (secrets / "sealing.key").unlink()
    page = text(a, PAGE)
    assert "Another service, " + MODEL in page and "can't be read any more" in page
    assert "removed" in a.post(PAGE + "/remove").headers["location"]


def test_what_was_typed_is_in_no_web_address(here, service):
    a, join_ = admin(app_of()), typed(password="no")
    r = a.post(PAGE, data=join_)
    assert r.status_code == 400 and "location" not in r.headers and r.headers["cache-control"] == "no-store" and MINE not in unescape(r.text)
    for query in (f"?choice=service:other&address=https://evil.example.net/v1&theirs={MODEL}", "?choice=openai:other&name=some-model"):
        page = a.get(PAGE + query).text
        assert "evil.example.net" not in page and MODEL not in page and "some-model" not in page and 'value="anthropic:claude-sonnet-5-6" checked' in page


@pytest.mark.parametrize("key_like", ["sk-x", "gsk-like-invented-KEY-00001111222233334444", "a1" * 10, "abcdefghij" * 3])
def test_a_models_name_that_looks_like_a_key_is_refused_and_not_shown_again(here, service, key_like):
    a = admin(app_of())
    for data in (typed(theirs=key_like, key=""), form("openai:other", "", name=key_like), typed(address=f"{AT}/{key_like}", password="no")):
        r = a.post(PAGE, data=data)
        assert r.status_code == 400 and key_like not in unescape(r.text)
        assert "address" in data and key_like in data["address"] or "That looks like a key" in r.text
    here.rollback()
    assert outside_key.kept(here) is None


def test_a_models_name_without_separators_is_taken_together_with_a_key(here, service):
    a, name = admin(app_of()), "gpt4ominideployment2024eastus"
    r = a.post(PAGE, data=typed(theirs=name, key=""))
    assert r.status_code == 400 and "If it is the model's name, enter the key too." in unescape(r.text)
    for key in ("too-short", name, name + "-more", name[:-4]):  # no key, and the same in both fields
        assert a.post(PAGE, data=typed(theirs=name, key=key)).status_code == 400, key
    assert "Enter the model's name there" in unescape(a.post(PAGE, data=typed(theirs="sk-invented")).text)  # with a key too
    here.rollback()
    assert outside_key.kept(here) is None
    assert a.post(PAGE, data=typed(theirs=name)).status_code == 303
    here.rollback()
    assert outside_key.kept(here)["model"] == name and outside_key.read(here) == MINE


def test_real_names_of_models_dont_look_like_keys():
    for name in ("claude-3-5-sonnet-20241022", "meta-llama/Llama-3.3-70B-Instruct-Turbo", "cognitivecomputations/dolphin-mixtral-8x22b", "@cf/meta/llama-3.1-8b-instruct-fp8-fast",
                 "accounts/fireworks/models/deepseek-v3p1", "ft:gpt-4o-mini-2024-07-18:an-org::AbC12dEf", "nvidia/llama-3.1-nemotron-ultra-253b-v1:free", "1234567890123456789"):
        assert not outside_key.looks_like_a_key(name), name


def test_the_pages_name_its_host(here, service):
    join(here)
    with pytest.raises(outbound.HeldForApproval):
        send(here, made(here))
    here.commit()
    a = admin(app_of())
    page = text(a, "/requests")
    assert NAME in page and "OpenAI" not in page and "Anthropic" not in page
    approved(here)
    send(here, made(here), _job(here))
    here.commit()
    assert NAME in text(a, "/requests/sent") or NAME in text(a, "/requests")


# ---------------------------------------------------------------- the gateway's own answer, for the two providers

@pytest.mark.parametrize("data", [
    [{"model_name": ["x"], "litellm_params": {"model": "x"}}], [{"model_name": "outside-reader", "litellm_params": {"model": ["x"]}}],
    [{"model_name": "outside-reader", "litellm_params": {"model": "x", "api_base": 5}}], [{"model_name": {}, "litellm_params": {"model": 5, "api_base": ["x"]}}],
    [{"model_name": "x", "litellm_params": {"model": "x", "api_base": "http://[x"}}]])
def test_a_malformed_answer_of_the_gateway_makes_the_request_wait(here, monkeypatch, data):
    clean, gw = ready(here), Gateway(monkeypatch)
    for listed in (data, NOW["data"] + data):
        says(listed)
        try:
            send(here, clean)
        except outbound.GateShut:
            here.rollback()
        else:  # one that says all that is asked, with another entry that is odd
            assert listed is not data and [b["api_key"] for b in gw.asked] == [KEY]


def test_the_gateway_has_its_time_for_the_whole_answer(here, monkeypatch):
    clean, gw = ready(here), Gateway(monkeypatch)
    monkeypatch.setattr("tealeaves.llm.ROUTES_TIMEOUT", 0.2)
    over = threading.Event()
    NOW["then"] = lambda: over.wait(3)  # as one whose every pause is short enough
    t0 = time.monotonic()
    with pytest.raises(ModelServerDown, match="isn't answering") as e:
        send(here, clean)
    over.set()
    assert e.value.gateway and time.monotonic() - t0 < 2 and gw.asked == []
    assert isinstance(e.value.__cause__, (TimeoutError, httpx.TransportError))
