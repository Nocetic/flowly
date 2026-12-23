"""Ready flows the owner starts from (``profiles.workflows.templates``).

A template is a list of steps in the agent's own form (``graph_from_steps``)
with its words in each language the apps speak. The apps show the list and
make a flow of the chosen one with ``create`` and its graph, so a template
costs no new way to create, and a phone or a remote host offers the same
ones as Desktop. A flow made from a template is a draft like any other: what
it needs and the owner has not connected (Gmail, a channel, a repository) is
said by the save checks, on the step that needs it.

Every agent step and every channel belongs to the host's main agent
(``default``); the owner picks another on the canvas. A schedule runs in
the time zone the app asked in.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from flowly.workflows.edit import graph_from_steps
from flowly.workflows.models import graph_json

#: The host's main agent, the one every step of a template is given to.
MAIN_AGENT = "default"
#: The languages a template's words come in; any other is answered in the first.
LANGUAGES = ("en", "tr", "es")
#: What a template may need the owner to have connected, in the apps' words by id.
NEEDS = ("calendar", "gmail", "telegram", "github")
#: The pictures an app may draw for a template.
ICONS = ("sun", "mail", "chat", "github", "web", "week")

Words = Mapping[str, str]
Steps = Callable[[Words, str], list[dict[str, Any]]]


@dataclass(frozen=True)
class Template:
    id: str
    icon: str
    needs: tuple[str, ...]
    steps: Steps


def _devices(ref: str, name: str, text: str) -> dict[str, Any]:
    return {"ref": ref, "kind": "send", "name": name, "config": {"target": {"kind": "devices"}, "text": text}}


def _agent(ref: str, name: str, task: str, answer: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    # Every one of them only reads and writes words: a passing error, or a restart, is tried once more.
    config: dict[str, Any] = {"profile": MAIN_AGENT, "task": task, "retry": 1}
    if answer:
        config["answer"] = answer
    return {"ref": ref, "kind": "agent", "name": name, "config": config}


def _morning_brief(w: Words, tz: str) -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "name": w["start"],
         "config": {"schedule": {"kind": "cron", "expr": "0 8 * * 1-5", "tz": tz}}},
        _agent("brief", w["agent"], w["task"]),
        _devices("send", w["send"], "{{brief}}"),
    ]


def _important_mail(w: Words, _tz: str) -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "name": w["start"], "config": {"event": {"kind": "email"}}},
        _agent("triage", w["agent"], w["task"], answer=[
            {"name": "important", "type": "yes_no"},
            {"name": "summary", "type": "text"},
        ]),
        {"ref": "is_important", "kind": "check", "name": w["check"],
         "config": {"ref": "triage", "field": "important", "is": True}},
        {**_devices("send", w["send"], "{{start.subject}}: {{triage.summary}}"), "port": "yes"},
    ]


def _chat_summary(w: Words, _tz: str) -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "name": w["start"], "config": {"event": {
            "kind": "message", "profile": MAIN_AGENT, "channel": "telegram", "contains": w["word"],
            "where": "direct",  # the answer is the owner's day: never in a group
        }}},
        _agent("summary", w["agent"], w["task"]),
        {"ref": "reply", "kind": "send", "name": w["send"], "config": {"target": {
            "kind": "channel", "profile": MAIN_AGENT, "channel": "telegram", "to": "{{start.chat_id}}",
        }, "text": "{{summary}}"}},
    ]


def _github_issues(w: Words, _tz: str) -> list[dict[str, Any]]:
    # The repository is the owner's to name: the save checks ask for it on the start.
    return [
        {"ref": "start", "kind": "when", "name": w["start"], "config": {"event": {
            "kind": "github", "repo": "", "on": ["issue_opened"],
        }}},
        _agent("triage", w["agent"], w["task"]),
        _devices("send", w["send"], "{{triage}}\n{{start.url}}"),
    ]


def _web_form(w: Words, _tz: str) -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "name": w["start"], "config": {"event": {"kind": "webhook", "fields": [
            {"name": "name", "type": "text"},
            {"name": "email", "type": "text"},
            {"name": "message", "type": "text"},
        ]}}},
        _agent("reply", w["agent"], w["task"]),
        # To whoever filled the form in; every mail waits for the owner's yes, so nothing else asks.
        {"ref": "send", "kind": "send", "name": w["send"], "config": {
            "target": {"kind": "email", "to": "{{start.email}}", "subject": w["subject"]}, "text": "{{reply}}",
        }},
    ]


def _weekly_review(w: Words, tz: str) -> list[dict[str, Any]]:
    return [
        {"ref": "start", "kind": "when", "name": w["start"],
         "config": {"schedule": {"kind": "cron", "expr": "0 17 * * 5", "tz": tz}}},
        _agent("review", w["agent"], w["task"]),
        _devices("send", w["send"], "{{review}}"),
    ]


TEMPLATES: tuple[Template, ...] = (
    Template("morning-brief", "sun", ("calendar", "gmail"), _morning_brief),
    Template("important-mail", "mail", ("gmail",), _important_mail),
    Template("chat-summary", "chat", ("telegram",), _chat_summary),
    Template("github-issues", "github", ("github",), _github_issues),
    Template("web-form", "web", ("gmail",), _web_form),
    Template("weekly-review", "week", ("calendar", "gmail"), _weekly_review),
)

WORDS: dict[str, dict[str, dict[str, str]]] = {
    "en": {
        "morning-brief": {
            "name": "Morning brief",
            "description": "Every weekday at 08:00, your day’s calendar and important mail in a few lines, on your devices.",
            "start": "Weekdays at 08:00",
            "agent": "Write the brief",
            "task": "Summarize today’s Google Calendar events and the important e-mails that came in since yesterday "
                    "in short bullet points. Put anything that needs an answer today first.",
            "send": "To my devices",
        },
        "important-mail": {
            "name": "Tell me about important mail",
            "description": "Each new e-mail is read; only the ones that matter reach your devices, in one line.",
            "start": "New e-mail",
            "agent": "Is it important?",
            "task": "Read this e-mail: {{start}}\nIt is important when it needs an answer or an action from me soon, "
                    "or comes from a person I work with. Newsletters, ads and automatic notices are not. Give a one "
                    "sentence summary.",
            "check": "Important?",
            "send": "To my devices",
        },
        "chat-summary": {
            "name": "Summary on Telegram",
            "description": "Write “summary” to your agent on Telegram and get your day’s calendar and mail back there.",
            "word": "summary",
            "start": "“summary” on Telegram",
            "agent": "Write the summary",
            "task": "Summarize today’s Google Calendar events and today’s important e-mails in short bullet points.",
            "send": "Reply on Telegram",
        },
        "github-issues": {
            "name": "New GitHub issues",
            "description": "When an issue is opened in your repository, a short summary and a suggested next step reach "
                           "your devices.",
            "start": "Issue opened",
            "agent": "Read the issue",
            "task": "A new issue was opened: {{start.title}} ({{start.url}}) by {{start.author}}.\n{{start}}\n"
                    "Summarize it in two sentences and suggest a label and the next step.",
            "send": "To my devices",
        },
        "web-form": {
            "name": "Answer a web form",
            "description": "Your site sends a form to the flow’s address; the agent writes a reply, and it is "
                           "mailed to whoever wrote once you say yes.",
            "start": "Form sent",
            "agent": "Write a reply",
            "task": "{{start.name}} wrote through the web form:\n{{start.message}}\n"
                    "Write a short, friendly reply. Promise nothing you do not know. Write only the text of the e-mail.",
            "send": "Reply by e-mail",
            "subject": "Your message",
        },
        "weekly-review": {
            "name": "Weekly review",
            "description": "Every Friday at 17:00, what your week held and what is still open for next week.",
            "start": "Fridays at 17:00",
            "agent": "Review the week",
            "task": "Look back on this week: my Google Calendar events and the important e-mails. List what got done, "
                    "what is still open and what next week holds, in short bullet points.",
            "send": "To my devices",
        },
    },
    "tr": {
        "morning-brief": {
            "name": "Sabah özeti",
            "description": "Hafta içi her sabah 08:00’de günün takvimi ve önemli e-postalar birkaç satırda cihazlarına gelir.",
            "start": "Hafta içi 08:00",
            "agent": "Özeti yaz",
            "task": "Bugünkü Google Takvim etkinliklerimi ve dünden beri gelen önemli e-postaları kısa maddelerle "
                    "özetle. Bugün cevap bekleyenleri en başa koy.",
            "send": "Cihazlarıma",
        },
        "important-mail": {
            "name": "Önemli e-postaları bildir",
            "description": "Her yeni e-posta okunur; yalnızca önemli olanlar tek satırla cihazlarına gelir.",
            "start": "Yeni e-posta",
            "agent": "Önemli mi?",
            "task": "Bu e-postayı oku: {{start}}\nYakında benden cevap ya da iş bekliyorsa veya birlikte çalıştığım "
                    "birinden geldiyse önemlidir. Bültenler, reklamlar ve otomatik bildirimler önemli değildir. Tek "
                    "cümlelik bir özet yaz.",
            "check": "Önemli mi?",
            "send": "Cihazlarıma",
        },
        "chat-summary": {
            "name": "Telegram’dan özet",
            "description": "Telegram’dan ajanına “özet” yaz, günün takvimi ve e-postaları aynı sohbete gelsin.",
            "word": "özet",
            "start": "Telegram’da “özet”",
            "agent": "Özeti yaz",
            "task": "Bugünkü Google Takvim etkinliklerimi ve bugün gelen önemli e-postaları kısa maddelerle özetle.",
            "send": "Telegram’dan cevapla",
        },
        "github-issues": {
            "name": "Yeni GitHub konuları",
            "description": "Deponda yeni bir konu açılınca kısa bir özet ve önerilen sonraki adım cihazlarına gelir.",
            "start": "Konu açıldı",
            "agent": "Konuyu oku",
            "task": "Yeni bir konu açıldı: {{start.title}} ({{start.url}}), açan {{start.author}}.\n{{start}}\n"
                    "İki cümleyle özetle, bir etiket ve sonraki adımı öner.",
            "send": "Cihazlarıma",
        },
        "web-form": {
            "name": "Web formuna cevap",
            "description": "Siten formu akışın adresine gönderir; ajan bir cevap yazar ve sen onaylayınca "
                           "yazan kişiye e-postayla gider.",
            "start": "Form gönderildi",
            "agent": "Cevabı yaz",
            "task": "{{start.name}} web formundan şunu yazdı:\n{{start.message}}\n"
                    "Kısa ve sıcak bir cevap yaz. Bilmediğin bir şeyin sözünü verme. Yalnızca e-postanın metnini yaz.",
            "send": "E-postayla cevapla",
            "subject": "Mesajın hakkında",
        },
        "weekly-review": {
            "name": "Haftalık değerlendirme",
            "description": "Her cuma 17:00’de haftanın neler getirdiği ve gelecek haftaya ne kaldığı.",
            "start": "Cuma 17:00",
            "agent": "Haftayı değerlendir",
            "task": "Bu haftaya bak: Google Takvim etkinliklerim ve önemli e-postalar. Nelerin bittiğini, nelerin açık "
                    "kaldığını ve gelecek haftanın neler getirdiğini kısa maddelerle yaz.",
            "send": "Cihazlarıma",
        },
    },
    "es": {
        "morning-brief": {
            "name": "Resumen de la mañana",
            "description": "Cada día laborable a las 08:00, tu calendario del día y el correo importante en pocas "
                           "líneas, en tus dispositivos.",
            "start": "Laborables a las 08:00",
            "agent": "Escribir el resumen",
            "task": "Resume los eventos de hoy en mi Google Calendar y los correos importantes que llegaron desde ayer "
                    "en viñetas breves. Pon primero lo que necesita respuesta hoy.",
            "send": "A mis dispositivos",
        },
        "important-mail": {
            "name": "Avísame del correo importante",
            "description": "Cada correo nuevo se lee; solo los que importan llegan a tus dispositivos, en una línea.",
            "start": "Correo nuevo",
            "agent": "¿Es importante?",
            "task": "Lee este correo: {{start}}\nEs importante cuando pide una respuesta o una acción mía pronto, o "
                    "viene de alguien con quien trabajo. Boletines, anuncios y avisos automáticos no lo son. Da un "
                    "resumen de una frase.",
            "check": "¿Importante?",
            "send": "A mis dispositivos",
        },
        "chat-summary": {
            "name": "Resumen en Telegram",
            "description": "Escribe “resumen” a tu agente en Telegram y recibe allí tu calendario y tu correo del día.",
            "word": "resumen",
            "start": "“resumen” en Telegram",
            "agent": "Escribir el resumen",
            "task": "Resume los eventos de hoy en mi Google Calendar y los correos importantes de hoy en viñetas breves.",
            "send": "Responder en Telegram",
        },
        "github-issues": {
            "name": "Issues nuevos en GitHub",
            "description": "Cuando se abre un issue en tu repositorio, un resumen breve y un siguiente paso sugerido "
                           "llegan a tus dispositivos.",
            "start": "Issue abierto",
            "agent": "Leer el issue",
            "task": "Se abrió un issue nuevo: {{start.title}} ({{start.url}}) de {{start.author}}.\n{{start}}\n"
                    "Resúmelo en dos frases y sugiere una etiqueta y el siguiente paso.",
            "send": "A mis dispositivos",
        },
        "web-form": {
            "name": "Responder a un formulario web",
            "description": "Tu sitio envía un formulario a la dirección del flujo; el agente escribe una respuesta y, "
                           "cuando la apruebas, llega por correo a quien escribió.",
            "start": "Formulario enviado",
            "agent": "Escribir la respuesta",
            "task": "{{start.name}} escribió en el formulario web:\n{{start.message}}\n"
                    "Escribe una respuesta breve y amable. No prometas nada que no sepas. Escribe solo el texto del correo.",
            "send": "Responder por correo",
            "subject": "Sobre tu mensaje",
        },
        "weekly-review": {
            "name": "Repaso semanal",
            "description": "Cada viernes a las 17:00, lo que trajo tu semana y lo que queda abierto para la próxima.",
            "start": "Viernes a las 17:00",
            "agent": "Repasar la semana",
            "task": "Repasa esta semana: mis eventos de Google Calendar y los correos importantes. Enumera lo que se "
                    "hizo, lo que sigue abierto y lo que trae la próxima semana, en viñetas breves.",
            "send": "A mis dispositivos",
        },
    },
}


def language_of(locale: Any) -> str:
    """The template language for an app's locale ("tr-TR" → "tr"); English for any other."""
    if isinstance(locale, str):
        base = locale.strip().replace("_", "-").split("-", 1)[0].lower()
        if base in LANGUAGES:
            return base
    return LANGUAGES[0]


def time_zone(value: Any) -> str:
    """The IANA zone a template's schedules run in; UTC when the app named none.

    Raises ``ValueError`` for a name that is not a zone: a schedule in the
    wrong zone would run at the wrong hour without a word.
    """
    if value is None:
        return "UTC"
    if not isinstance(value, str) or not value or len(value) > 64:
        raise ValueError("timeZone must be an IANA time zone, such as Europe/Istanbul.")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise ValueError(f'"{value}" is not a time zone; use an IANA name, such as Europe/Istanbul.') from exc
    return value


def templates_json(locale: Any = None, tz: Any = None) -> list[dict[str, Any]]:
    """Every template in the owner's language, each with the graph ``create`` takes.

    Raises ``ValueError`` for a time zone that is not one.
    """
    language = language_of(locale)
    zone = time_zone(tz)
    listed: list[dict[str, Any]] = []
    for template in TEMPLATES:
        words = WORDS[language][template.id]
        listed.append({
            "id": template.id,
            "icon": template.icon,
            "name": words["name"],
            "description": words["description"],
            "needs": list(template.needs),
            "graph": graph_json(graph_from_steps(template.steps(words, zone))),
        })
    return listed
