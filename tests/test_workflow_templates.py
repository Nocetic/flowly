"""Ready flows: every one builds, passes the save checks in every language, and says what it needs."""

from __future__ import annotations

from typing import Any

import pytest

from flowly.workflows.models import parse_graph
from flowly.workflows.templates import (
    ICONS,
    LANGUAGES,
    MAIN_AGENT,
    NEEDS,
    TEMPLATES,
    WORDS,
    language_of,
    templates_json,
    time_zone,
)
from flowly.workflows.validate import CheckEnv, check


def connected_env(**changes: Any) -> CheckEnv:
    """A host where the main agent has every channel and Gmail is connected."""
    settings: dict[str, Any] = {
        "profiles": frozenset({MAIN_AGENT}),
        "code_ready": lambda profile: "",
        "folder_allowed": lambda profile, folder: "",
        "channel_connected": lambda profile, channel: True,
        "scan": lambda text: "",
        "email_connected": lambda: True,
    }
    settings.update(changes)
    return CheckEnv(**settings)


def by_id(listed: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in listed}


def test_there_are_six_with_their_own_ids_icons_and_needs() -> None:
    ids = [template.id for template in TEMPLATES]
    assert len(ids) == len(set(ids)) == 6
    for template in TEMPLATES:
        assert template.icon in ICONS, template.id
        assert set(template.needs) <= set(NEEDS), template.id


def test_every_language_has_every_word_of_every_template() -> None:
    assert set(WORDS) == set(LANGUAGES)
    for template in TEMPLATES:
        keys = set(WORDS["en"][template.id])
        for language in LANGUAGES:
            words = WORDS[language][template.id]
            assert set(words) == keys, (language, template.id)
            assert all(text.strip() for text in words.values()), (language, template.id)


@pytest.mark.parametrize("language", LANGUAGES)
def test_every_template_builds_and_only_the_repository_is_left_to_the_owner(language: str) -> None:
    for item in templates_json(language, "Europe/Istanbul"):
        graph = parse_graph(item["graph"])
        errors = [problem for problem in check(graph, connected_env()) if problem.level == "error"]
        if item["id"] == "github-issues":
            # The one thing a template cannot know: which repository.
            assert [problem.code for problem in errors] == ["TRIGGER_INVALID"], (language, errors)
            assert "owner/name" in errors[0].message
        else:
            assert errors == [], (language, item["id"], errors)


def test_each_step_belongs_to_the_main_agent_and_the_schedules_to_the_asked_zone() -> None:
    listed = by_id(templates_json("tr", "Europe/Istanbul"))
    for item in listed.values():
        for node in item["graph"]["nodes"]:
            config = node["config"]
            if node["kind"] == "agent":
                assert config["profile"] == MAIN_AGENT
            if "schedule" in config:
                assert config["schedule"]["tz"] == "Europe/Istanbul"
            if config.get("event", {}).get("kind") == "message":
                assert config["event"]["profile"] == MAIN_AGENT
            if config.get("target", {}).get("kind") == "channel":
                assert config["target"]["profile"] == MAIN_AGENT
    brief = listed["morning-brief"]["graph"]["nodes"][0]["config"]["schedule"]
    assert brief == {"kind": "cron", "expr": "0 8 * * 1-5", "tz": "Europe/Istanbul"}


def test_the_words_are_the_asked_language() -> None:
    tr = by_id(templates_json("tr-TR"))
    assert tr["morning-brief"]["name"] == "Sabah özeti"
    start = tr["chat-summary"]["graph"]["nodes"][0]
    assert start["config"]["event"]["contains"] == "özet"
    assert by_id(templates_json("es"))["chat-summary"]["graph"]["nodes"][0]["config"]["event"]["contains"] == "resumen"
    assert by_id(templates_json("de"))["morning-brief"]["name"] == "Morning brief"
    assert by_id(templates_json(None))["morning-brief"]["name"] == "Morning brief"


def test_a_reply_goes_back_to_the_chat_the_message_came_from() -> None:
    graph = by_id(templates_json("en"))["chat-summary"]["graph"]
    reply = [node for node in graph["nodes"] if node["kind"] == "send"][0]
    assert reply["config"]["target"] == {
        "kind": "channel", "profile": MAIN_AGENT, "channel": "telegram", "to": "{{start.chat_id}}",
    }


def test_each_template_says_exactly_what_it_sends_and_tries_a_read_once_more() -> None:
    for item in templates_json("tr"):
        for node in item["graph"]["nodes"]:
            if node["kind"] == "send":
                # Never the message, form or issue that started it, whole.
                assert node["config"]["text"].strip() and "{{start}}" not in node["config"]["text"], item["id"]
            if node["kind"] == "agent":
                assert node["config"]["retry"] == 1, item["id"]


def test_the_owners_day_is_never_told_in_a_group() -> None:
    listed = by_id(templates_json("en"))
    assert listed["chat-summary"]["graph"]["nodes"][0]["config"]["event"]["where"] == "direct"


@pytest.mark.parametrize("language", LANGUAGES)
def test_a_form_is_answered_to_whoever_filled_it_in(language: str) -> None:
    """The mail itself waits for the owner's yes, so the flow asks nothing before it."""
    form = by_id(templates_json(language))["web-form"]
    assert [node["kind"] for node in form["graph"]["nodes"]] == ["when", "agent", "send"]
    assert form["graph"]["nodes"][2]["config"]["target"]["to"] == "{{start.email}}" and "gmail" in form["needs"]


def test_the_checked_ways_are_wired() -> None:
    mail = by_id(templates_json("en"))["important-mail"]["graph"]
    assert {(edge["port"], edge["to"]) for edge in mail["edges"] if edge["from"] == "n3"} == {("yes", "n4")}


def test_what_is_not_connected_is_said_on_the_step_and_does_not_block_the_list() -> None:
    env = connected_env(channel_connected=lambda profile, channel: False, email_connected=lambda: False)
    listed = by_id(templates_json("en"))
    chat = [problem.code for problem in check(parse_graph(listed["chat-summary"]["graph"]), env)]
    assert "CHANNEL_NOT_CONNECTED" in chat
    mail = [problem.code for problem in check(parse_graph(listed["important-mail"]["graph"]), env)]
    assert "EMAIL_NOT_CONNECTED" in mail


def test_a_named_zone_is_kept_none_is_utc_and_anything_else_is_refused() -> None:
    assert time_zone("America/New_York") == "America/New_York"
    assert time_zone(None) == "UTC"
    for bad in ("Mars/Olympus", "", 5, "x" * 65, "../etc/passwd"):
        with pytest.raises(ValueError):
            time_zone(bad)


def test_language_of_a_locale() -> None:
    assert language_of("tr") == "tr"
    assert language_of("TR_tr") == "tr"
    assert language_of("es-419") == "es"
    assert language_of("fr") == "en"
    assert language_of(7) == "en"
