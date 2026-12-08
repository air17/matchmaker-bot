import asyncio
import json
import re
import time
from collections import defaultdict
from dataclasses import dataclass, replace
from urllib.parse import quote

import gspread_asyncio
from google.oauth2.service_account import Credentials
from gspread.exceptions import APIError
from gspread.utils import absolute_range_name, numericise_all

import config

ROSTER = "Пользователи"
SUMMARY = "Топ мэтчей"
QUESTION_HEADER = ["Имя", "Username", "Ответ"]
ROSTER_HEADER = ["ID пользователя", "Имя", "Username", "Пол", "Ищет", "Статус"]
SUMMARY_HEADER = ["Пользователь", "Лучший мэтч", "Совпадений", "Совпавшие вопросы"]
PERSONAL_HEADER = ["Мэтч", "Совпадений", "Совпавшие вопросы"]
QUESTION_TAB = re.compile(r"Вопрос (\d+)")
MOVING_TAB = re.compile(r"__matchmaker_move_\d+")


class SheetsConfigurationError(Exception):
    pass


class StaleMetadata(Exception):
    pass


class AnswerChanged(Exception):
    """The answer cell changed between the lookup and the conditional write."""


def get_creds():
    return Credentials.from_service_account_file(
        config.GOOGLE_CREDENTIALS_FILE,
        scopes=["https://www.googleapis.com/auth/spreadsheets"],
    )


class ClientManager(gspread_asyncio.ClientManager):
    async def before_gspread_call(self, method, args, kwargs):
        pass  # The library's debug logger includes spreadsheet data and request arguments.

    async def handle_gspread_error(self, error, method, args, kwargs):
        raise error

    async def handle_requests_error(self, error, method, args, kwargs):
        raise error

    async def request(self, method, spreadsheet_id, *args, **kwargs):
        if not spreadsheet_id:
            raise SheetsConfigurationError("Missing spreadsheet ID")
        client = await self.authorize()
        # Use the HTTP client to avoid open_by_key's extra metadata request.
        # The manager still applies the existing 1.1 second rate limit.
        return await self._call(
            getattr(client.gc.http_client, method), spreadsheet_id, *args, **kwargs
        )


@dataclass(frozen=True)
class Tab:
    id: int
    title: str
    rows: int
    columns: int
    index: int = 0


def _json_size(value):
    # requests serializes non-ASCII text as escape sequences by default.
    return len(json.dumps(value).encode("utf-8"))


def batches(units, field, max_bytes, max_operations, **extra):
    """Pack groups that must execute atomically into bounded request bodies."""
    envelope = _json_size({field: [], **extra})
    current = []
    size = envelope
    for requests in units:
        unit_size = sum(_json_size(item) + 2 for item in requests)
        if envelope + unit_size - 2 > max_bytes or len(requests) > max_operations:
            raise SheetsConfigurationError(
                "A Google Sheets request exceeds the batch limits"
            )
        if current and (
            size + unit_size - 2 > max_bytes
            or len(current) + len(requests) > max_operations
        ):
            yield {field: current, **extra}
            current = []
            size = envelope
        current.extend(requests)
        size += unit_size
    if current:
        yield {field: current, **extra}


def _cell(value):
    if value is None or value == "":
        return {}
    if isinstance(value, (int, float)):
        return {"userEnteredValue": {"numberValue": value}}
    return {"userEnteredValue": {"stringValue": str(value)}}


def _update_cells(tab, rows, first=0, end=None, width=None):
    target = {"sheetId": tab.id, "startRowIndex": first}
    if end is not None:
        target["endRowIndex"] = end
    if width is not None:
        target["endColumnIndex"] = width
    return {
        "updateCells": {"range": target, "rows": rows, "fields": "userEnteredValue"}
    }


def _replace_answer(tab, index, seen, answer):
    return {
        "findReplace": {
            "find": seen,
            "replacement": answer,
            "matchCase": True,
            "matchEntireCell": True,
            "range": {
                "sheetId": tab.id,
                "startRowIndex": index,
                "endRowIndex": index + 1,
                "startColumnIndex": 2,
                "endColumnIndex": 3,
            },
        }
    }


def _table_updates(tab, rows, max_bytes):
    """Replace values, clearing any stale rows in the last request."""
    page = []
    first = 0
    size = (
        _json_size(_update_cells(tab, [], 0, tab.rows)) + len('{"requests": []}') + 16
    )
    for values in rows:
        row = {"values": [_cell(value) for value in values]}
        row_size = _json_size(row) + 2
        if page and size + row_size > max_bytes:
            yield [_update_cells(tab, page, first, first + len(page))]
            first += len(page)
            page = []
            size = (
                _json_size(_update_cells(tab, [], first, tab.rows))
                + len('{"requests": []}')
                + 16
            )
        page.append(row)
        size += row_size
    yield [_update_cells(tab, page, first)]


def _resize(tab, rows, columns):
    grid = {"rowCount": max(tab.rows, rows), "columnCount": max(tab.columns, columns)}
    return {
        "updateSheetProperties": {
            "properties": {"sheetId": tab.id, "gridProperties": grid},
            "fields": "gridProperties.rowCount,gridProperties.columnCount",
        }
    }


def _rename(tab, title):
    return {
        "updateSheetProperties": {
            "properties": {"sheetId": tab.id, "title": title},
            "fields": "title",
        }
    }


def _delete_tab(tab):
    return {"deleteSheet": {"sheetId": tab.id}}


def _header_format(tab, **bounds):
    return {
        "repeatCell": {
            "range": {
                "sheetId": tab.id,
                "startRowIndex": 0,
                "endRowIndex": 1,
                **bounds,
            },
            "cell": {"userEnteredFormat": {"textFormat": {"bold": True}}},
            "fields": "userEnteredFormat.textFormat.bold",
        }
    }


def _column_width(tab, start, end, size):
    return {
        "updateDimensionProperties": {
            "range": {
                "sheetId": tab.id,
                "dimension": "COLUMNS",
                "startIndex": start,
                "endIndex": end,
            },
            "properties": {"pixelSize": size},
            "fields": "pixelSize",
        }
    }


def _question_format(tab):
    return [
        _header_format(tab, startColumnIndex=0, endColumnIndex=1),
        {
            "repeatCell": {
                "range": {
                    "sheetId": tab.id,
                    "startColumnIndex": 2,
                    "endColumnIndex": 3,
                },
                "cell": {
                    "userEnteredFormat": {
                        "backgroundColor": {"red": 0.92, "green": 1, "blue": 0.92}
                    }
                },
                "fields": "userEnteredFormat.backgroundColor",
            }
        },
        _column_width(tab, 2, 3, 1000),
    ]


def _result_format(tab):
    return [
        _header_format(tab),
        _column_width(tab, 0, 2 if tab.title == SUMMARY else 1, 250),
    ]


def _question_tabs(tabs):
    return [
        title
        for title in tabs
        if QUESTION_TAB.fullmatch(title) or MOVING_TAB.fullmatch(title)
    ]


def _heading(rows):
    return str(rows[0][0]) if rows and rows[0] else ""


def _question_sources(texts, values):
    """Match existing tabs to new positions, preferring the question text over the title."""
    chosen = {}
    available = set(values)
    positions = {f"Вопрос {index}": text for index, text in enumerate(texts, 1)}
    by_header = defaultdict(list)

    for title, text in positions.items():
        if title in available and _heading(values[title]) == text:
            chosen[title] = title
            available.remove(title)
    for title, rows in values.items():
        if title in available:
            by_header[_heading(rows)].append(title)
    for title, text in positions.items():
        if title not in chosen and by_header[text]:
            source = by_header[text].pop(0)
            chosen[title] = source
            available.remove(source)
    for title in positions:
        if title not in chosen and title in available:
            # The old importer retained rows in place when an admin replaced a question.
            chosen[title] = title
            available.remove(title)
    return chosen, available


def _personal_titles(users):
    titles = {}
    seen = {SUMMARY}
    for user in users:
        if user["status"] != "complete":
            continue
        base = f"Топ {user['name']}"
        title = base[:100]
        if title in seen:
            suffix = f" ({user['user_id']})"
            title = base[: 100 - len(suffix)] + suffix
            while title in seen:
                suffix += "_"
                title = base[: 100 - len(suffix)] + suffix
        titles[user["user_id"]] = title
        seen.add(title)
    return titles


def _remove_rows(tab, indices):
    """Delete ranges from bottom to top so each original index stays valid."""
    if not indices:
        return
    ordered = sorted(set(indices), reverse=True)
    start, end = ordered[0], ordered[0] + 1
    for index in ordered[1:]:
        if index + 1 != start:
            yield _delete_rows(tab, start, end)
            end = index + 1
        start = index
    yield _delete_rows(tab, start, end)


def _delete_rows(tab, start, end):
    return {
        "deleteDimension": {
            "range": {
                "sheetId": tab.id,
                "dimension": "ROWS",
                "startIndex": start,
                "endIndex": end,
            }
        }
    }


class GoogleSheets:
    def __init__(
        self,
        *,
        spreadsheet_a=config.SPREADSHEET_A_ID,
        spreadsheet_b=config.SPREADSHEET_B_ID,
        spreadsheet_c=config.SPREADSHEET_C_ID,
        call=None,
        metadata_ttl=config.GOOGLE_METADATA_TTL,
        max_bytes=config.GOOGLE_BATCH_MAX_BYTES,
        max_operations=config.GOOGLE_BATCH_MAX_OPERATIONS,
    ):
        self.a, self.b, self.c = spreadsheet_a, spreadsheet_b, spreadsheet_c
        self.call = (
            call
            or ClientManager(get_creds, gspread_timeout=config.GOOGLE_TIMEOUT).request
        )
        self.metadata_ttl = metadata_ttl
        self.max_bytes = max_bytes
        self.max_operations = max_operations
        self._metadata = {}

    async def _call(self, method, spreadsheet, *args, **kwargs):
        try:
            return await self.call(method, spreadsheet, *args, **kwargs)
        except Exception as error:
            self._metadata.pop(spreadsheet, None)
            if isinstance(error, APIError) and error.response.status_code == 400:
                message = error.error.get("message", "").lower()
                if any(
                    fragment in message
                    for fragment in (
                        "no grid with id",
                        "no sheet with id",
                        "exceeds grid limits",
                        "unable to parse range",
                        "already exists",
                        "invalid sheet id",
                    )
                ):
                    raise StaleMetadata() from error
            raise

    async def _tabs(self, spreadsheet, *, refresh=False):
        cached = self._metadata.get(spreadsheet)
        if not refresh and cached and time.monotonic() < cached[0]:
            return cached[1]
        response = await self._call(
            "fetch_sheet_metadata",
            spreadsheet,
            params={
                "fields": "spreadsheetId,sheets(properties(sheetId,title,index,gridProperties(rowCount,columnCount)))"
            },
        )
        tabs = {}
        for sheet in response.get("sheets", []):
            properties = sheet["properties"]
            grid = properties.get("gridProperties")
            if grid:
                tab = Tab(
                    properties["sheetId"],
                    properties["title"],
                    grid["rowCount"],
                    grid["columnCount"],
                    properties.get("index", 0),
                )
                tabs[tab.title] = tab
        self._metadata[spreadsheet] = (time.monotonic() + self.metadata_ttl, tabs)
        return tabs

    async def _write(
        self,
        spreadsheet,
        units,
        *,
        method="batch_update",
        field="requests",
        verify_answers=False,
        **extra,
    ):
        bodies = batches(units, field, self.max_bytes, self.max_operations, **extra)
        while body := await asyncio.to_thread(next, bodies, None):
            result = await self._call(method, spreadsheet, body=body)
            if verify_answers:
                replacements = sum("findReplace" in request for request in body[field])
                if replacements:
                    changed = sum(
                        reply.get("findReplace", {}).get("occurrencesChanged", 0)
                        for reply in result.get("replies", [])
                    )
                    if changed != replacements:
                        raise AnswerChanged()

    async def _read(self, spreadsheet, titles, cells):
        values = {}
        groups = []
        size = 0
        tabs = self._metadata[spreadsheet][1]
        for title in titles:
            tab = tabs[title]
            bounds = cells
            if tab.columns < 3 and cells in ("A:C", "A1:C2"):
                end = "AB"[tab.columns - 1]
                bounds = f"A:{end}" if cells == "A:C" else f"A1:{end}{min(2, tab.rows)}"
            elif tab.rows < 2 and cells == "A1:C2":
                bounds = "A1:C1"
            a1 = absolute_range_name(title, bounds)
            cost = len(quote(a1, safe="")) + len("&ranges=")
            if groups and (len(groups) >= self.max_operations or size + cost > 7000):
                await self._read_group(spreadsheet, groups, values)
                groups, size = [], 0
            groups.append((title, a1))
            size += cost
        if groups:
            await self._read_group(spreadsheet, groups, values)
        return values

    async def _read_group(self, spreadsheet, groups, values):
        result = await self._call(
            "values_batch_get", spreadsheet, [a1 for _, a1 in groups]
        )
        for (title, _), item in zip(groups, result["valueRanges"], strict=True):
            values[title] = item.get("values", [])

    async def _ensure_tabs(self, spreadsheet, tabs, plans):
        """Create and format missing tabs, using explicit IDs inside atomic requests."""
        used_ids = {tab.id for tab in tabs.values()}
        new = {}
        requests = []
        next_id = max(used_ids, default=0) + 1
        for title, rows, columns, formatter in plans:
            if title in tabs or title in new:
                continue
            while next_id in used_ids or next_id > 2147483647:
                next_id = next_id % 2147483647 + 1
            tab = Tab(next_id, title, rows, columns)
            new[title] = tab
            used_ids.add(next_id)
            next_id += 1
            add = {
                "addSheet": {
                    "properties": {
                        "title": title,
                        "sheetId": tab.id,
                        "gridProperties": {"rowCount": rows, "columnCount": columns},
                    }
                }
            }
            requests.append([add, *(formatter(tab) if formatter else [])])
        if requests:
            await self._write(spreadsheet, requests)
            tabs = {**tabs, **new}
            self._metadata[spreadsheet] = (time.monotonic() + self.metadata_ttl, tabs)
        return tabs

    async def sync_questions(self):
        tabs = await self._tabs(self.a, refresh=True)
        if not tabs:
            return []
        first = min(tabs.values(), key=lambda tab: tab.index)
        result = await self._call(
            "values_get", self.a, absolute_range_name(first.title)
        )
        rows = result.get("values", [])
        if not rows:
            return []
        keys = rows[0]
        if len(set(keys)) != len(keys):
            raise SheetsConfigurationError("Duplicate question headers")
        questions = {}
        for row in rows[1:]:
            record = dict(
                zip(keys, numericise_all(row, empty2zero=False, default_blank=""))
            )
            text = record.get("Question_Text")
            if text:
                questions[str(text)] = [
                    str(value).strip()
                    for key, value in record.items()
                    if key.startswith("Option_") and value and str(value).strip()
                ]
        return [
            {"text": text, "options": options} for text, options in questions.items()
        ]

    async def sync_answers(self, questions):
        """Read all available question tabs and return the rows in question order."""
        tabs = await self._tabs(self.b, refresh=True)
        rows = await self._read(self.b, _question_tabs(tabs), "A:C")
        texts = [q["text"] for q in questions]
        chosen, _ = _question_sources(texts, rows)
        return [
            {
                "name": str(row[0]).strip(),
                "question_text": text,
                "answer_text": str(row[2]).strip(),
            }
            for index, text in enumerate(texts, 1)
            for row in rows.get(chosen.get(f"Вопрос {index}"), [])[2:]
            if len(row) >= 3 and str(row[0]).strip() and str(row[2]).strip()
        ]

    async def ensure_question_sheets(self, questions):
        tabs = await self._tabs(self.b)
        question_tabs = _question_tabs(tabs)
        headers = await self._read(self.b, question_tabs, "A1:C2")
        chosen, available = _question_sources((q.text for q in questions), headers)

        # Using the question's header lets answers travel with their question when A is reordered.
        # A retry recognizes tabs that had already been moved to their temporary titles.
        moving = [
            (tabs[source], title) for title, source in chosen.items() if title != source
        ]
        staged = [
            [_rename(tab, f"__matchmaker_move_{tab.id}")]
            for tab, _ in moving
            if not MOVING_TAB.fullmatch(tab.title)
        ]
        if len(available) == len(tabs) and available:
            tabs = await self._ensure_tabs(self.b, tabs, [(ROSTER, 100, 10, None)])
        structure = (
            staged
            + [
                [_delete_tab(tabs[title])]
                for title in question_tabs
                if title in available
            ]
            + [[_rename(tab, title)] for tab, title in moving]
        )
        if structure:
            await self._write(self.b, structure)
            removed = available | {tab.title for tab, _ in moving}
            tabs = {title: tab for title, tab in tabs.items() if title not in removed}
            tabs.update((title, replace(tab, title=title)) for tab, title in moving)
            self._metadata[self.b] = (time.monotonic() + self.metadata_ttl, tabs)

        plans = [
            (f"Вопрос {index}", 100, 3, _question_format)
            for index in range(1, len(questions) + 1)
        ]
        tabs = await self._ensure_tabs(self.b, tabs, plans)
        resize = []
        headers_to_write = []
        for index, question in enumerate(questions, 1):
            title = f"Вопрос {index}"
            current = headers.get(chosen.get(title), [])
            if (
                _heading(current) != question.text
                or len(current) < 2
                or current[1] != QUESTION_HEADER
            ):
                tab = tabs[title]
                if tab.columns < 3 or tab.rows < 2:
                    resize.append([_resize(tab, 2, 3)])
                    tabs[title] = replace(
                        tab, rows=max(2, tab.rows), columns=max(3, tab.columns)
                    )
                headers_to_write.append(
                    [
                        {
                            "range": absolute_range_name(title, "A1:C2"),
                            "values": [[question.text], QUESTION_HEADER],
                        }
                    ]
                )
        if resize:
            await self._write(self.b, resize)
        await self._write(
            self.b,
            headers_to_write,
            method="values_batch_update",
            field="data",
            valueInputOption="RAW",
        )
        return tabs

    async def upsert_answers(self, questions, exports, *, reconcile):
        if not exports:
            return {}
        positions = {
            question.text: f"Вопрос {index}"
            for index, question in enumerate(questions, 1)
        }
        groups = defaultdict(list)
        for export in exports:
            groups[positions[export.question_text]].append(export)
        tabs = await self._tabs(self.b)
        rows = await self._read(
            self.b, (title for title in groups if title in tabs), "A:C"
        )
        if any(
            _heading(rows.get(title, [])) != items[0].question_text
            for title, items in groups.items()
        ):
            tabs = await self.ensure_question_sheets(questions)
            rows = await self._read(self.b, groups, "A:C")

        def locate_rows():
            located = defaultdict(list)
            observations = {}
            for title, items in groups.items():
                existing = rows[title]
                if _heading(existing) != items[0].question_text:
                    raise StaleMetadata()
                by_name = defaultdict(list)
                for index, row in enumerate(existing[2:], 2):
                    if row and row[0]:
                        by_name[str(row[0]).strip()].append(index)
                for export in items:
                    matches = by_name[export.name]
                    seen = ""
                    index = matches[0] if matches else None
                    # Match the importer's existing last-nonblank-row precedence.
                    for candidate in reversed(matches):
                        row = existing[candidate]
                        if len(row) >= 3 and str(row[2]).strip():
                            seen = str(row[2])
                            index = candidate
                            break
                    observations[export.key] = export, seen.strip() or None
                    located[title].append(
                        (export, index, seen, [i for i in matches if i != index])
                    )
            return located, observations

        located, observations = await asyncio.to_thread(locate_rows)
        chosen = await reconcile(observations)

        def plan():
            updates, duplicates = [], []
            for title, items in located.items():
                tab = tabs[title]
                existing = rows[title]
                next_row = max(2, len(existing))
                changes = []
                redundant = []
                for export, index, seen, extra in items:
                    if export.key not in chosen:
                        continue
                    answer = chosen[export.key]
                    profile = [export.name, export.username or ""]
                    if index is None:
                        index = next_row
                        next_row += 1
                    redundant.extend(extra)
                    if seen and seen.strip() != answer:
                        changes.append([_replace_answer(tab, index, seen, answer)])
                    if not seen or profile != (existing[index] + ["", ""])[:2]:
                        data = profile if seen else [*profile, answer]
                        changes.append(
                            [
                                _update_cells(
                                    tab,
                                    [{"values": [_cell(v) for v in data]}],
                                    index,
                                    index + 1,
                                    len(data),
                                )
                            ]
                        )
                if next_row > tab.rows:
                    updates.append([_resize(tab, max(next_row, tab.rows + 50), 3)])
                updates.extend(changes)
                duplicates.extend(
                    [absolute_range_name(title, f"A{index + 1}:C{index + 1}")]
                    for index in redundant
                )
            return updates, duplicates

        updates, duplicates = await asyncio.to_thread(plan)
        try:
            await self._write(self.b, updates, verify_answers=True)
            await self._write(
                self.b, duplicates, method="values_batch_clear", field="ranges"
            )
        finally:
            if any("updateSheetProperties" in unit[0] for unit in updates):
                self._metadata.pop(self.b, None)
        return chosen

    async def _write_tables(self, spreadsheet, tables, formatter=None):
        tabs = await self._tabs(spreadsheet)
        tabs = await self._ensure_tabs(
            spreadsheet,
            tabs,
            [
                (title, max(100, len(rows)), 10, formatter)
                for title, rows in tables.items()
            ],
        )

        def structural_updates():
            for title, rows in tables.items():
                tab = tabs[title]
                width = len(rows[0])
                if tab.rows < len(rows) or tab.columns < width:
                    yield [
                        _resize(
                            tab,
                            max(len(rows), tab.rows + 25)
                            if len(rows) > tab.rows
                            else tab.rows,
                            width,
                        )
                    ]

        resize = list(structural_updates())
        if resize:
            await self._write(spreadsheet, resize)
            self._metadata.pop(spreadsheet, None)
        await self._write(
            spreadsheet,
            (
                unit
                for title, rows in tables.items()
                for unit in _table_updates(tabs[title], rows, self.max_bytes)
            ),
        )

    async def update_user_roster(self, users):
        fields = ("user_id", "name", "username", "gender", "looking_for", "status")
        rows = [ROSTER_HEADER, *[[user[key] for key in fields] for user in users]]
        await self._write_tables(self.b, {ROSTER: rows})

    async def publish_matches(self, tables):
        await self._write_tables(self.c, tables, _result_format)

    async def clear_users_from_sheets(self, deleted_users, active_users):
        names = {user["name"] for user in deleted_users if user["name"]}
        if not names:
            return
        tabs = await self._tabs(self.b)
        rows = await self._read(self.b, _question_tabs(tabs), "A:A")

        def plan():
            for title, values in rows.items():
                matches = [
                    index
                    for index, value in enumerate(values[2:], 2)
                    if value and str(value[0]).strip() in names
                ]
                yield from ([request] for request in _remove_rows(tabs[title], matches))

        try:
            await self._write(self.b, plan())
        finally:
            self._metadata.pop(self.b, None)

        current = {*_personal_titles(active_users).values(), SUMMARY}
        candidates = {f"Топ {name}"[:100] for name in names}
        candidates.update(
            f"Топ {user['name']}"[: 100 - len(f" ({user['user_id']})")]
            + f" ({user['user_id']})"
            for user in deleted_users
            if user["name"]
        )
        tabs = await self._tabs(self.c)
        targets = [
            tab
            for title, tab in tabs.items()
            if title in candidates and title not in current
        ]
        if len(targets) == len(tabs) and targets:
            tabs = await self._ensure_tabs(
                self.c, tabs, [(SUMMARY, 100, 10, _result_format)]
            )
        if targets:
            await self._write(self.c, ([_delete_tab(tab)] for tab in targets))
            self._metadata.pop(self.c, None)


def match_tables(users, summary, personal):
    titles = _personal_titles(users)
    tables = {SUMMARY: [SUMMARY_HEADER, *summary]}
    tables.update(
        (
            titles[uid],
            [PERSONAL_HEADER, *(match.spreadsheet_row() for match in matches)],
        )
        for uid, matches in personal.items()
    )
    return tables
