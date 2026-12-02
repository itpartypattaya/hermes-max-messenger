"""Generate the README diagrams (architecture, bridge flow) in English and Russian.

Usage: python docs/diagrams.py docs
Style: baoyu-diagram (dark slate canvas, semantic colours, monospace). No external fonts: a README shows
an SVG as an image, and an SVG shown as an image cannot load external resources.
"""
import sys
from pathlib import Path
from xml.sax.saxutils import escape

C = {
    "primary": ("rgba(8,51,68,0.4)", "#22d3ee"),
    "secondary": ("rgba(6,78,59,0.4)", "#34d399"),
    "tertiary": ("rgba(76,29,149,0.4)", "#a78bfa"),
    "accent": ("rgba(120,53,15,0.3)", "#fbbf24"),
    "alert": ("rgba(136,19,55,0.4)", "#fb7185"),
    "neutral": ("rgba(30,41,59,0.5)", "#94a3b8"),
    "highlight": ("rgba(59,130,246,0.3)", "#60a5fa"),
}
BG = "#0f172a"
MARK_COLORS = {"slate": "#94a3b8", "cyan": "#22d3ee", "emerald": "#34d399", "rose": "#fb7185",
               "violet": "#a78bfa", "amber": "#fbbf24", "blue": "#60a5fa"}


def head(w, h, title):
    markers = "".join(
        f'<marker id="a-{n}" markerWidth="10" markerHeight="7" refX="9" refY="3.5" orient="auto-start-reverse">'
        f'<polygon points="0 0, 10 3.5, 0 7" fill="{c}"/></marker>' for n, c in MARK_COLORS.items())
    return (f'<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 {w} {h}" role="img" aria-label="{escape(title)}">'
            f'<title>{escape(title)}</title>'
            '<style>text{font-family:"JetBrains Mono","SF Mono","Cascadia Code","DejaVu Sans Mono",Menlo,Consolas,'
            'monospace}</style>'
            f'<defs>{markers}<pattern id="grid" width="40" height="40" patternUnits="userSpaceOnUse">'
            '<path d="M 40 0 L 0 0 0 40" fill="none" stroke="#1e293b" stroke-width="0.5"/></pattern></defs>'
            f'<rect width="{w}" height="{h}" rx="10" fill="{BG}"/><rect width="{w}" height="{h}" rx="10" fill="url(#grid)"/>')


def text(x, y, s, size=9, color="#94a3b8", weight=400, anchor="start", italic=False, bg=False):
    out = ""
    if bg:
        width = len(s) * size * 0.62 + 6
        left = x - width / 2 if anchor == "middle" else x - width if anchor == "end" else x - 3
        out += f'<rect x="{left:.1f}" y="{y - size:.1f}" width="{width:.1f}" height="{size + 4}" fill="{BG}"/>'
    style = ' font-style="italic"' if italic else ""
    return out + (f'<text x="{x}" y="{y}" fill="{color}" font-size="{size}" font-weight="{weight}" '
                  f'text-anchor="{anchor}"{style}>{escape(s)}</text>')


def box(x, y, w, h, kind, title, subs=(), rx=6):
    fill, stroke = C[kind]
    out = (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{BG}"/>'
           f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="{rx}" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>')
    lines = 1 + len(subs)
    top = y + h / 2 - (lines - 1) * 7 + 4
    out += text(x + w / 2, top, title, 11, "white", 600, "middle")
    for i, s in enumerate(subs):
        out += text(x + w / 2, top + 15 + i * 13, s, 9, "#94a3b8", 400, "middle")
    return out


def region(x, y, w, h, color, label, dash="8,4"):
    return (f'<rect x="{x}" y="{y}" width="{w}" height="{h}" rx="12" fill="none" stroke="{color}" stroke-width="1" '
            f'stroke-dasharray="{dash}"/>' + (text(x + 12, y + 17, label, 9, color, 600, bg=True) if label else ""))


def cylinder(x, y, w, name, sub):
    fill, stroke = C["tertiary"]
    h, ry = 54, 7
    return (f'<rect x="{x}" y="{y + ry}" width="{w}" height="{h - ry}" fill="{BG}"/>'
            f'<ellipse cx="{x + w / 2}" cy="{y + ry}" rx="{w / 2}" ry="{ry}" fill="{BG}"/>'
            f'<ellipse cx="{x + w / 2}" cy="{y + h}" rx="{w / 2}" ry="{ry}" fill="{BG}"/>'
            f'<rect x="{x}" y="{y + ry}" width="{w}" height="{h - ry}" fill="{fill}"/>'
            f'<ellipse cx="{x + w / 2}" cy="{y + h}" rx="{w / 2}" ry="{ry}" fill="{fill}" stroke="{stroke}" stroke-width="1.5"/>'
            f'<line x1="{x}" y1="{y + ry}" x2="{x}" y2="{y + h}" stroke="{stroke}" stroke-width="1.5"/>'
            f'<line x1="{x + w}" y1="{y + ry}" x2="{x + w}" y2="{y + h}" stroke="{stroke}" stroke-width="1.5"/>'
            f'<rect x="{x + 1}" y="{y + ry}" width="{w - 2}" height="{h - ry - 1}" fill="{fill}"/>'
            f'<ellipse cx="{x + w / 2}" cy="{y + ry}" rx="{w / 2}" ry="{ry}" fill="#1e1b4b" stroke="{stroke}" stroke-width="1.5"/>'
            + text(x + w / 2, y + 30, name, 10, "white", 600, "middle")
            + text(x + w / 2, y + 43, sub, 8, "#c4b5fd", 400, "middle"))


def arrow(points, color="slate", both=False, dashed=False, width=1.5):
    d = "M " + " L ".join(f"{px},{py}" for px, py in points)
    dash = ' stroke-dasharray="6,3"' if dashed else ""
    start = f' marker-start="url(#a-{color})"' if both else ""
    return (f'<path d="{d}" fill="none" stroke="{MARK_COLORS[color]}" stroke-width="{width}"{dash}{start} '
            f'marker-end="url(#a-{color})"/>')


# ---------------------------------------------------------------- architecture

ARCH = {
    "en": {
        "title": "max-messenger: what runs where",
        "subtitle": "Hermes plugin + sidecar process. Dashed outlines are process and trust boundaries.",
        "operator": ("You (operator)", "Telegram app"),
        "botapi": ("Telegram Bot API", "api.telegram.org · the Hermes bot"),
        "host": "Hermes host · one OS user (anything running as it can reach the session)",
        "gw": "Hermes gateway process · plugin",
        "adapter": ("Telegram adapter", "Hermes, incoming messages"),
        "hook": ("pre_gateway_dispatch hook", "bridge topic → skip: never the model"),
        "agent": ("Agent", "model + skill"),
        "tools": ("max_* tools", "access gate", "send: human yes"),
        "sc": "Sidecar process · own venv",
        "sc_note": "one per Hermes profile · flock",
        "bridge": ("Bridge", "topics · posts · card · summaries"),
        "rs": ("Read · send", "read back · journal"),
        "pymax": ("PyMax 2.5.0 client", "restore-only MAX session"),
        "contacts": ("Your contacts", "in MAX"),
        "max": ("MAX servers", "api.oneme.ru"),
        "data": "Plugin data dir · 0700 · files 0600 · keep out of backups",
        "journal": ("journal.jsonl", "sends"),
        "bridgedb": ("bridge.db", "topics · posts · links"),
        "session": ("session.db", "MAX session token"),
        "voice": ("voice-summary", "short process per long voice"),
        "prov": ("Your providers", "model · speech-to-text"),
        "l_updates": "updates", "l_posts": "posts · voice · pins", "l_say": "bridge_say",
        "l_say2": "commands", "l_tools": "read · draft", "l_tools2": "send", "l_socket": "unix socket",
        "l_ws": "WebSocket", "l_model": "model calls", "l_voice": "voice → STT, text → model",
        "l_token": "+ bot token",
        "legend": "Legend",
        "lg": [("#fbbf24", "8,4", "one OS user: a trust boundary"),
               ("#64748b", "8,4", "a separate process"),
               ("#fb7185", None, "keeps bridge topics from the model"),
               ("#a78bfa", None, "files on disk")],
    },
    "ru": {
        "title": "max-messenger: что где работает",
        "subtitle": "Плагин Hermes + отдельный процесс sidecar. Пунктир — границы процессов и доверия.",
        "operator": ("Вы (оператор)", "приложение Telegram"),
        "botapi": ("Telegram Bot API", "api.telegram.org · бот Hermes"),
        "host": "Машина Hermes · один пользователь ОС (всё, что от него запущено, достаёт до сессии)",
        "gw": "Процесс gateway Hermes · плагин",
        "adapter": ("Адаптер Telegram", "Hermes, входящие сообщения"),
        "hook": ("Хук pre_gateway_dispatch", "ветка моста → skip: не к модели"),
        "agent": ("Агент", "модель + скилл"),
        "tools": ("Тулы max_*", "проверка доступа", "отправка: «да»"),
        "sc": "Процесс sidecar · свой venv",
        "sc_note": "один на профиль Hermes · flock",
        "bridge": ("Мост", "ветки · посты · карточка · саммари"),
        "rs": ("Чтение · отправка", "перечитать · журнал"),
        "pymax": ("Клиент PyMax 2.5.0", "только сохранённая сессия"),
        "contacts": ("Ваши контакты", "в MAX"),
        "max": ("Серверы MAX", "api.oneme.ru"),
        "data": "Каталог данных плагина · 0700 · файлы 0600 · не класть в бэкапы",
        "journal": ("journal.jsonl", "отправки"),
        "bridgedb": ("bridge.db", "ветки · посты · связи"),
        "session": ("session.db", "токен сессии MAX"),
        "voice": ("voice-summary", "короткий процесс на голосовое"),
        "prov": ("Ваши провайдеры", "модель · распознавание"),
        "l_updates": "апдейты", "l_posts": "посты · голос · закреп", "l_say": "bridge_say",
        "l_say2": "команды", "l_tools": "чтение", "l_tools2": "отправка", "l_socket": "unix-сокет",
        "l_ws": "WebSocket", "l_model": "запросы к модели", "l_voice": "голос → STT, текст → модель",
        "l_token": "+ токен бота",
        "legend": "Обозначения",
        "lg": [("#fbbf24", "8,4", "один пользователь ОС: граница доверия"),
               ("#64748b", "8,4", "отдельный процесс"),
               ("#fb7185", None, "не пускает ветки моста к модели"),
               ("#a78bfa", None, "файлы на диске")],
    },
}


def architecture(L):
    W, H = 1130, 800
    o = [head(W, H, L["title"])]
    o.append(text(30, 38, L["title"], 16, "white", 700))
    o.append(text(30, 56, L["subtitle"], 9))
    # regions
    o.append(region(230, 160, 690, 610, "#fbbf24", L["host"]))
    o.append(region(250, 190, 310, 345, "#64748b", L["gw"]))
    o.append(region(630, 190, 270, 345, "#64748b", L["sc"]))
    o.append(text(642, 222, L["sc_note"], 8, "#64748b"))
    o.append(region(250, 560, 650, 100, "#a78bfa", L["data"], dash="4,4"))
    o.append(region(630, 680, 270, 70, "#64748b", "", dash="8,4"))
    # arrows (under the boxes)
    o.append(arrow([(200, 108), (440, 108)], "cyan", both=True))
    o.append(arrow([(490, 136), (490, 218)], "cyan"))
    o.append(text(496, 152, L["l_updates"], 8, "#67e8f9", bg=True))
    o.append(arrow([(850, 290), (850, 136)], "cyan"))
    o.append(text(844, 152, L["l_posts"], 8, "#67e8f9", anchor="end", bg=True))
    o.append(arrow([(400, 268), (400, 290)], "slate"))
    o.append(arrow([(540, 319), (650, 319)], "rose"))
    o.append(text(595, 311, L["l_say"], 8, "#fda4af", anchor="middle", bg=True))
    o.append(text(595, 334, L["l_say2"], 8, "#fda4af", anchor="middle", bg=True))
    o.append(arrow([(540, 401), (650, 401)], "emerald", both=True))
    o.append(text(595, 393, L["l_tools"], 8, "#6ee7b7", anchor="middle", bg=True))
    o.append(text(595, 416, L["l_tools2"], 8, "#6ee7b7", anchor="middle", bg=True))
    o.append(text(595, 450, L["l_socket"], 8, "#e2e8f0", anchor="middle", weight=600, bg=True))
    o.append(text(595, 462, "0600", 8, "#e2e8f0", anchor="middle", weight=600, bg=True))
    o.append(arrow([(880, 481), (960, 481)], "slate", both=True))
    o.append(text(920, 473, L["l_ws"], 8, "#cbd5e1", anchor="middle", bg=True))
    o.append(arrow([(1030, 346), (1030, 453)], "slate", both=True))
    o.append(arrow([(780, 510), (780, 586)], "violet"))
    o.append(arrow([(880, 319), (910, 319), (910, 715), (902, 715)], "emerald", dashed=True))
    o.append(arrow([(630, 715), (200, 715)], "amber", dashed=True))
    o.append(text(415, 707, L["l_voice"], 8, "#fcd34d", anchor="middle", bg=True))
    o.append(arrow([(270, 420), (115, 420), (115, 688)], "amber", dashed=True))
    o.append(text(121, 560, L["l_model"], 8, "#fcd34d", bg=True))
    o.append(text(595, 478, L["l_token"], 8, "#94a3b8", anchor="middle", italic=True, bg=True))
    # boxes
    o.append(box(30, 80, 170, 56, "primary", *L["operator"][:1], L["operator"][1:]))
    o.append(box(440, 80, 430, 56, "primary", L["botapi"][0], L["botapi"][1:]))
    o.append(box(270, 218, 270, 50, "primary", L["adapter"][0], L["adapter"][1:]))
    o.append(box(270, 290, 270, 58, "alert", L["hook"][0], L["hook"][1:]))
    o.append(box(270, 372, 125, 96, "highlight", L["agent"][0], L["agent"][1:]))
    o.append(box(415, 372, 125, 96, "primary", L["tools"][0], L["tools"][1:]))
    o.append(box(650, 290, 230, 58, "secondary", L["bridge"][0], L["bridge"][1:]))
    o.append(box(650, 372, 230, 58, "secondary", L["rs"][0], L["rs"][1:]))
    o.append(box(650, 452, 230, 58, "secondary", L["pymax"][0], L["pymax"][1:]))
    o.append(box(960, 290, 140, 56, "neutral", L["contacts"][0], L["contacts"][1:]))
    o.append(box(960, 453, 140, 56, "neutral", L["max"][0], L["max"][1:]))
    o.append(cylinder(285, 588, 170, *L["journal"]))
    o.append(cylinder(490, 588, 170, *L["bridgedb"]))
    o.append(cylinder(695, 588, 170, *L["session"]))
    o.append(box(645, 690, 240, 50, "secondary", L["voice"][0], L["voice"][1:]))
    o.append(box(30, 688, 170, 56, "accent", L["prov"][0], L["prov"][1:]))
    # legend
    lx, ly = 945, 560
    o.append(text(lx, ly, L["legend"], 9, "white", 600))
    for i, (color, dash, label) in enumerate(L["lg"]):
        y = ly + 18 + i * 34
        da = f' stroke-dasharray="{dash}"' if dash else ""
        o.append(f'<rect x="{lx}" y="{y - 9}" width="26" height="14" rx="3" fill="none" stroke="{color}" '
                 f'stroke-width="1.5"{da}/>')
        words, line, lines = label.split(), "", []
        for wd in words:
            if len(line) + len(wd) + 1 > 21:
                lines.append(line)
                line = wd
            else:
                line = (line + " " + wd).strip()
        lines.append(line)
        for j, ln in enumerate(lines):
            o.append(text(lx + 34, y + 2 + j * 11, ln, 8, "#cbd5e1"))
    o.append("</svg>")
    return "".join(o)


# ---------------------------------------------------------------- bridge flow

FLOW = {
    "en": {
        "title": "max-messenger: the bridge in a direct chat with the bot",
        "subtitle": "One Telegram topic per MAX chat. What you write in a topic goes to MAX; the model is never asked.",
        "actors": ["Contact", "MAX", "Sidecar", "Telegram", "You", "Hermes hook", "Model"],
        "actor_sub": ["in MAX", "servers", "plugin process", "your DM with the bot", "operator", "gateway",
                      "agent"],
        "f1": "MAX → Telegram",
        "f2": "Telegram → MAX · no model, no approval card",
        "m": [
            "message · voice · file",
            "new message (PyMax)",
            "new chat: topic + pinned card",
            "post into the contact's topic",
            "voice ≥ 60 s: two lines in the caption",
            "you read it in the topic",
            "write in the topic: text · photo · file · voice",
            "update from the topic",
            "bridge topic → skip",
            "never reaches the model",
            "bridge_say (unix socket)",
            "send, then read it back",
            "delivered",
            "reaction on your message, or a note: unchecked · unknown · not sent",
        ],
        "opt": "opt",
        "optcond": "[voice summary on]",
        "note": ["!скрыть / !вернуть as a reply: hide a sender or show them again.",
                 "Lines starting with ! or / never go to MAX. Your own topics stay with the agent."],
    },
    "ru": {
        "title": "max-messenger: мост в личке с ботом",
        "subtitle": "Своя ветка Telegram на каждый чат MAX. Что вы пишете в ветке, уходит в MAX; модель не спрашивают.",
        "actors": ["Контакт", "MAX", "Sidecar", "Telegram", "Вы", "Хук Hermes", "Модель"],
        "actor_sub": ["в MAX", "серверы", "процесс плагина", "ваша личка с ботом", "оператор", "gateway",
                      "агент"],
        "f1": "MAX → Telegram",
        "f2": "Telegram → MAX · без модели и без карточки подтверждения",
        "m": [
            "сообщение · голосовое · файл",
            "новое сообщение (PyMax)",
            "новый чат: ветка + карточка",
            "пост в ветку контакта",
            "голосовое ≥ 60 с: две строки в подписи",
            "вы читаете в ветке",
            "пишете в ветке: текст · фото · файл · голос",
            "апдейт из ветки",
            "ветка моста → skip",
            "до модели не доходит",
            "bridge_say (unix-сокет)",
            "отправить и перечитать",
            "доставлено",
            "реакция на ваше сообщение или пометка: не проверено · неизвестно · не ушло",
        ],
        "opt": "opt",
        "optcond": "[саммари включены]",
        "note": ["!скрыть / !вернуть ответом на сообщение: скрыть отправителя или вернуть.",
                 "Строки с ! или / в MAX не уходят. Свои ветки остаются разговором с агентом."],
    },
}


def flow(L):
    W, H = 1140, 860
    xs = [90, 240, 400, 570, 740, 900, 1050]
    kinds = ["neutral", "neutral", "secondary", "primary", "primary", "alert", "highlight"]
    top, bottom = 90, 790
    o = [head(W, H, L["title"])]
    o.append(text(30, 38, L["title"], 16, "white", 700))
    o.append(text(30, 56, L["subtitle"], 9))
    for x in xs:
        o.append(f'<line x1="{x}" y1="{top + 46}" x2="{x}" y2="{bottom}" stroke="#334155" stroke-width="1" '
                 'stroke-dasharray="6,4"/>')
    m = L["m"]
    rows = {}

    def row(i, y):
        rows[i] = y
        return y

    # frames
    o.append(f'<rect x="20" y="152" width="{W - 40}" height="270" rx="6" fill="none" stroke="#475569" '
             'stroke-dasharray="4,3"/>')
    o.append(f'<rect x="20" y="152" width="{len(L["f1"]) * 6 + 20}" height="18" rx="4" fill="#1e293b" stroke="#475569"/>')
    o.append(text(30, 165, L["f1"], 9, "#e2e8f0", 600))
    o.append(f'<rect x="20" y="440" width="{W - 40}" height="330" rx="6" fill="none" stroke="#475569" '
             'stroke-dasharray="4,3"/>')
    o.append(f'<rect x="20" y="440" width="{len(L["f2"]) * 6 + 20}" height="18" rx="4" fill="#1e293b" stroke="#475569"/>')
    o.append(text(30, 453, L["f2"], 9, "#e2e8f0", 600))

    def msg(a, b, y, label, color="slate", dashed=False, num=None, shift=0):
        x1, x2 = xs[a], xs[b]
        d = 1 if x2 > x1 else -1
        s = arrow([(x1 + 6 * d, y), (x2 - 6 * d, y)], color, dashed=dashed)
        s += text((x1 + x2) / 2 + shift, y - 8, label, 9, "#e2e8f0", anchor="middle", bg=True)
        if num is not None:
            cx = x1 - 16 * d
            s += (f'<circle cx="{cx}" cy="{y}" r="8" fill="#0f2a4a" stroke="#60a5fa"/>'
                  + text(cx, y + 3, str(num), 8, "#60a5fa", 600, "middle"))
        return s

    def self_msg(a, y, label, color="slate", num=None):
        x = xs[a]
        s = arrow([(x + 6, y), (x + 36, y), (x + 36, y + 20), (x + 8, y + 20)], color)
        s += text(x + 42, y + 14, label, 9, "#e2e8f0", bg=True)
        if num is not None:
            s += (f'<circle cx="{x - 16}" cy="{y + 10}" r="8" fill="#0f2a4a" stroke="#60a5fa"/>'
                  + text(x - 16, y + 13, str(num), 8, "#60a5fa", 600, "middle"))
        return s

    o.append(msg(0, 1, 195, m[0], num=1))
    o.append(msg(1, 2, 237, m[1], "emerald", num=2))
    o.append(self_msg(2, 262, m[2], "emerald", num=3))
    o.append(msg(2, 3, 315, m[3], "cyan", num=4))
    # opt frame for the voice summary
    o.append('<rect x="320" y="333" width="330" height="46" rx="4" fill="none" stroke="#fbbf24" stroke-dasharray="4,3"/>')
    o.append('<rect x="320" y="333" width="34" height="16" rx="3" fill="rgba(120,53,15,0.6)" stroke="#fbbf24"/>')
    o.append(text(337, 345, L["opt"], 8, "#fbbf24", 600, "middle"))
    o.append(text(362, 345, L["optcond"], 8, "#fcd34d", italic=True))
    o.append(msg(2, 3, 369, m[4], "amber", num=5, shift=40))
    o.append(msg(3, 4, 405, m[5], "cyan", dashed=True, num=6))

    o.append(msg(4, 3, 490, m[6], "cyan", num=7, shift=-40))
    o.append(msg(3, 5, 532, m[7], "cyan", num=8))
    o.append(self_msg(5, 552, m[8], "rose", num=9))
    # blocked path to the model
    y = 600
    o.append(f'<line x1="{xs[5] + 6}" y1="{y}" x2="{xs[6] - 18}" y2="{y}" stroke="#fb7185" stroke-width="1.5" '
             'stroke-dasharray="4,3"/>')
    o.append(f'<path d="M {xs[6] - 16},{y - 8} L {xs[6] - 0},{y + 8} M {xs[6] - 16},{y + 8} L {xs[6] - 0},{y - 8}" '
             'stroke="#fb7185" stroke-width="2.5"/>')
    o.append(text((xs[5] + xs[6]) / 2 - 6, y - 8, m[9], 9, "#fda4af", anchor="middle", bg=True))
    o.append(msg(5, 2, 640, m[10], "rose", num=10))
    o.append(msg(2, 1, 682, m[11], "emerald", num=11))
    o.append(msg(1, 0, 718, m[12], "slate", dashed=True, num=12))
    o.append(msg(2, 3, 752, m[13], "cyan", num=13, shift=110))

    # actors on top of lifelines
    for i, x in enumerate(xs):
        o.append(box(x - 66, top, 132, 46, kinds[i], L["actors"][i], [L["actor_sub"][i]]))
    # note
    o.append(f'<rect x="20" y="{bottom + 8}" width="{W - 40}" height="40" rx="6" fill="rgba(30,41,59,0.8)" '
             'stroke="#475569"/>')
    for j, line in enumerate(L["note"]):
        o.append(text(34, bottom + 24 + j * 14, line, 9, "#cbd5e1"))
    o.append("</svg>")
    return "".join(o)


def main():
    out = Path(sys.argv[1])
    out.mkdir(parents=True, exist_ok=True)
    for lang in ("en", "ru"):
        suffix = "" if lang == "en" else ".ru"
        (out / f"architecture{suffix}.svg").write_text(architecture(ARCH[lang]), encoding="utf-8")
        (out / f"bridge-flow{suffix}.svg").write_text(flow(FLOW[lang]), encoding="utf-8")
    print("written to", out)


if __name__ == "__main__":
    main()
