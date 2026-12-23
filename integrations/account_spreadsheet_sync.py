from __future__ import annotations

import json
import os
import shutil
import threading
import time
from copy import deepcopy
from pathlib import Path


HEADERS = [
    "ID",
    "В приложении",
    "Логин / телефон",
    "Пароль 2FA",
    "Username (@)",
    "Имя",
    "Фамилия",
    "ФИО",
    "Страна",
    "Статус",
    "Папка",
    "Состояние",
    "Этап",
    "Health",
    "Прокси",
    "Session",
    "Telegram ID",
    "Возраст, дней",
    "Дата добавления",
    "Первое появление",
    "Последнее обновление",
    "Убран из приложения",
    "2FA статус",
    "2FA включена",
    "Аватар",
    "BIO",
    "Теги",
    "Устройство",
    "Клиент",
    "Экспорт",
    "Комментарий",
]

COMMENT_HEADER = "Комментарий"
ID_HEADER = "ID"
PHONE_HEADER = "Логин / телефон"


class AccountSpreadsheetSync:
    """Persistent account ledger + Excel/Google Sheets output.

    The ledger intentionally survives account removal from the main app.  That
    lets an operator keep a historical row for an account that used to be in
    the manager.  Plaintext 2FA passwords are retained only while the explicit
    `include_passwords` option is enabled.
    """

    def __init__(self, ledger_path: str | Path):
        self.ledger_path = Path(ledger_path)
        self._lock = threading.RLock()
        self.recovery_error = ""
        self._state = self._load()
        self._last_signature = None

    @staticmethod
    def _now() -> str:
        return time.strftime("%Y-%m-%d %H:%M:%S")

    def _load(self) -> dict:
        backup_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".bak")
        for candidate in (self.ledger_path, backup_path):
            if not candidate.exists():
                continue
            try:
                raw = json.loads(candidate.read_text(encoding="utf-8"))
                if not isinstance(raw, dict) or not isinstance(raw.get("records"), dict):
                    raise ValueError("invalid account ledger")
                if candidate != self.ledger_path:
                    # Preserve the damaged primary for manual diagnosis.
                    damaged = self.ledger_path.with_suffix(self.ledger_path.suffix + ".damaged")
                    if self.ledger_path.exists() and not damaged.exists():
                        shutil.copy2(self.ledger_path, damaged)
                    self.ledger_path.write_text(
                        json.dumps(raw, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8",
                    )
                return {"version": 1, "records": raw["records"]}
            except (OSError, ValueError, TypeError):
                continue
        if self.ledger_path.exists() or backup_path.exists():
            # Keep the manager usable, but freeze all spreadsheet writes until
            # the owner restores the damaged ledger. Do not lose its history.
            self.recovery_error = (
                "История аккаунтов повреждена: восстановите account-ledger.json "
                "из .bak или снимка состояния. Исходные файлы не перезаписаны."
            )
        return {"version": 1, "records": {}}

    def _save(self) -> None:
        self.ledger_path.parent.mkdir(parents=True, exist_ok=True)
        backup_path = self.ledger_path.with_suffix(self.ledger_path.suffix + ".bak")
        if self.ledger_path.exists():
            try:
                previous = json.loads(self.ledger_path.read_text(encoding="utf-8"))
                backup_tmp = backup_path.with_suffix(backup_path.suffix + ".tmp")
                if not any(
                    item.get("password_2fa")
                    for item in self._state.get("records", {}).values()
                    if isinstance(item, dict)
                ):
                    # Once password export is disabled, also clear old 2FA
                    # values in the rolling ledger backup.
                    for item in previous.get("records", {}).values():
                        if isinstance(item, dict):
                            item["password_2fa"] = ""
                    backup_tmp.write_text(
                        json.dumps(previous, ensure_ascii=False, separators=(",", ":")),
                        encoding="utf-8",
                    )
                else:
                    shutil.copy2(self.ledger_path, backup_tmp)
                os.replace(backup_tmp, backup_path)
            except (OSError, ValueError, TypeError):
                # Do not replace a good backup with a corrupt primary.
                pass
        tmp = self.ledger_path.with_suffix(self.ledger_path.suffix + ".tmp")
        tmp.write_text(
            json.dumps(self._state, ensure_ascii=False, separators=(",", ":")),
            encoding="utf-8",
        )
        os.replace(tmp, self.ledger_path)
        try:
            os.chmod(self.ledger_path, 0o600)
        except OSError:
            pass

    @staticmethod
    def _split_name(full_name: str) -> tuple[str, str]:
        parts = [part for part in str(full_name or "").strip().split() if part]
        if not parts:
            return "", ""
        if len(parts) == 1:
            return parts[0], ""
        return parts[0], " ".join(parts[1:])

    @staticmethod
    def _bool_label(value) -> str:
        if value is True:
            return "Да"
        if value is False:
            return "Нет"
        return "—"

    def _record_from_account(self, account: dict, *, include_passwords: bool) -> dict:
        full_name = str(account.get("name", "") or "").strip()
        first_name, last_name = self._split_name(full_name)
        username = str(account.get("username", "") or "").strip()
        if username and not username.startswith("@"):
            username = "@" + username
        tags = account.get("tags", [])
        if not isinstance(tags, (list, tuple, set)):
            tags = [tags] if tags else []
        client_profile = account.get("client_profile") if isinstance(account.get("client_profile"), dict) else {}
        return {
            "id": str(account.get("id", "") or "").strip(),
            "phone": str(account.get("phone", "") or "").strip(),
            "password_2fa": str(account.get("twoFA", "") or "") if include_passwords else "",
            "username": username,
            "first_name": first_name,
            "last_name": last_name,
            "full_name": full_name,
            "country": str(account.get("country", "") or ""),
            "status": str(account.get("status", "") or ""),
            "folder": str(account.get("_sheet_folder", account.get("folder", "")) or ""),
            "operator_state": str(account.get("_sheet_state", account.get("operator_state", "")) or ""),
            "stage": str(account.get("_sheet_stage", account.get("lifecycle_stage", "")) or ""),
            "health": str(account.get("_sheet_health", "") or ""),
            "proxy": str(account.get("_sheet_proxy", account.get("proxy", "")) or ""),
            "session": str(account.get("session", "") or ""),
            "telegram_user_id": str(account.get("telegram_user_id", "") or ""),
            "age_days": account.get("_sheet_age_days", ""),
            "added_at": str(account.get("added_at", account.get("created_at", "")) or ""),
            "twofa_status": str(account.get("twofa_status", "") or ""),
            "is_2fa_set": self._bool_label(account.get("is_2fa_set")),
            "avatar": self._bool_label(account.get("profile_has_avatar")),
            "bio": str(account.get("profile_bio", account.get("profile_target_bio", "")) or ""),
            "tags": ", ".join(str(item) for item in tags if str(item).strip()),
            "device": str(account.get("device_info", "") or ""),
            "client": str(client_profile.get("name", "") or ""),
            "export": str(account.get("_sheet_export", "") or ""),
        }

    def capture_accounts(self, accounts: list[dict], *, include_passwords: bool = False) -> bool:
        if self.recovery_error:
            return False
        now = self._now()
        current_ids = set()
        changed = False
        with self._lock:
            records = self._state.setdefault("records", {})
            for account in accounts:
                if not isinstance(account, dict):
                    continue
                record = self._record_from_account(account, include_passwords=include_passwords)
                account_id = record["id"] or record["phone"] or record["session"]
                if not account_id:
                    continue
                account_id = str(account_id)
                current_ids.add(account_id)
                previous = records.get(account_id, {}) if isinstance(records.get(account_id), dict) else {}
                first_seen = str(previous.get("first_seen", "") or now)
                merged = dict(previous)
                merged.update(record)
                merged.update({
                    "present": True,
                    "first_seen": first_seen,
                    "removed_at": "",
                })
                if not include_passwords:
                    merged["password_2fa"] = ""
                comparable_previous = dict(previous)
                comparable_previous.pop("last_seen", None)
                comparable_merged = dict(merged)
                comparable_merged.pop("last_seen", None)
                if comparable_merged != comparable_previous:
                    merged["last_seen"] = now
                    records[account_id] = merged
                    changed = True
                elif previous:
                    records[account_id] = previous

            for account_id, previous in list(records.items()):
                if not isinstance(previous, dict) or account_id in current_ids:
                    continue
                if previous.get("present") is not False:
                    updated = dict(previous)
                    updated["present"] = False
                    updated["removed_at"] = updated.get("removed_at") or now
                    if not include_passwords:
                        updated["password_2fa"] = ""
                    records[account_id] = updated
                    changed = True
                elif not include_passwords and previous.get("password_2fa"):
                    updated = dict(previous)
                    updated["password_2fa"] = ""
                    records[account_id] = updated
                    changed = True

            if changed:
                self._save()
        return changed

    def capture_historical_accounts(
        self, accounts: list[dict], *, include_passwords: bool = False, removed_at: str = ""
    ) -> int:
        """Import known old/quarantined accounts without marking them as current."""
        if self.recovery_error:
            return 0
        imported = 0
        fallback_removed_at = str(removed_at or self._now())
        with self._lock:
            records = self._state.setdefault("records", {})
            for account in accounts:
                if not isinstance(account, dict):
                    continue
                record = self._record_from_account(account, include_passwords=include_passwords)
                account_id = record["id"] or record["phone"] or record["session"]
                if not account_id:
                    continue
                account_id = str(account_id)
                previous = records.get(account_id)
                if isinstance(previous, dict) and previous.get("present") is True:
                    continue
                if isinstance(previous, dict):
                    merged = dict(previous)
                    for key, value in record.items():
                        if value not in ("", None):
                            merged[key] = value
                else:
                    merged = dict(record)
                first_seen = str(
                    merged.get("first_seen")
                    or account.get("added_at")
                    or account.get("created_at")
                    or fallback_removed_at
                )
                merged.update({
                    "present": False,
                    "first_seen": first_seen,
                    "last_seen": str(merged.get("last_seen") or fallback_removed_at),
                    "removed_at": str(merged.get("removed_at") or fallback_removed_at),
                })
                if not include_passwords:
                    merged["password_2fa"] = ""
                if merged != previous:
                    records[account_id] = merged
                    imported += 1
            if imported:
                self._save()
        return imported

    def records(self) -> list[dict]:
        with self._lock:
            items = [deepcopy(item) for item in self._state.get("records", {}).values() if isinstance(item, dict)]
        items.sort(
            key=lambda item: (
                0 if item.get("present") else 1,
                str(item.get("country", "")),
                str(item.get("phone", "")),
                str(item.get("id", "")),
            )
        )
        return items

    @staticmethod
    def _rows(records: list[dict], comments: dict[str, str] | None = None) -> list[list]:
        comments = comments or {}
        rows = []
        for item in records:
            account_id = str(item.get("id", "") or "")
            phone = str(item.get("phone", "") or "")
            comment = comments.get(account_id, comments.get(phone, ""))
            rows.append([
                account_id,
                "Да" if item.get("present") else "Нет",
                phone,
                str(item.get("password_2fa", "") or ""),
                str(item.get("username", "") or ""),
                str(item.get("first_name", "") or ""),
                str(item.get("last_name", "") or ""),
                str(item.get("full_name", "") or ""),
                str(item.get("country", "") or ""),
                str(item.get("status", "") or ""),
                str(item.get("folder", "") or ""),
                str(item.get("operator_state", "") or ""),
                str(item.get("stage", "") or ""),
                str(item.get("health", "") or ""),
                str(item.get("proxy", "") or ""),
                str(item.get("session", "") or ""),
                str(item.get("telegram_user_id", "") or ""),
                item.get("age_days", ""),
                str(item.get("added_at", "") or ""),
                str(item.get("first_seen", "") or ""),
                str(item.get("last_seen", "") or ""),
                str(item.get("removed_at", "") or ""),
                str(item.get("twofa_status", "") or ""),
                str(item.get("is_2fa_set", "") or ""),
                str(item.get("avatar", "") or ""),
                str(item.get("bio", "") or ""),
                str(item.get("tags", "") or ""),
                str(item.get("device", "") or ""),
                str(item.get("client", "") or ""),
                str(item.get("export", "") or ""),
                str(comment or ""),
            ])
        return rows

    @staticmethod
    def _normalise_excel_sheet_name(name: str) -> str:
        value = str(name or "Аккаунты").strip() or "Аккаунты"
        for char in '[]:*?/\\':
            value = value.replace(char, "_")
        return value[:31] or "Аккаунты"

    @staticmethod
    def _existing_comments_from_matrix(values: list[list]) -> dict[str, str]:
        if not values:
            return {}
        headers = [str(value or "") for value in values[0]]
        try:
            id_index = headers.index(ID_HEADER)
        except ValueError:
            id_index = -1
        try:
            phone_index = headers.index(PHONE_HEADER)
        except ValueError:
            phone_index = -1
        try:
            comment_index = headers.index(COMMENT_HEADER)
        except ValueError:
            return {}
        result = {}
        for row in values[1:]:
            if comment_index >= len(row):
                continue
            comment = str(row[comment_index] or "").strip()
            if not comment:
                continue
            if id_index >= 0 and id_index < len(row) and str(row[id_index] or "").strip():
                result[str(row[id_index]).strip()] = comment
            if phone_index >= 0 and phone_index < len(row) and str(row[phone_index] or "").strip():
                result[str(row[phone_index]).strip()] = comment
        return result

    def sync_excel(self, path: str | Path, *, sheet_name: str = "Аккаунты") -> dict:
        try:
            from openpyxl import Workbook, load_workbook
            from openpyxl.styles import Alignment, Font, PatternFill
        except ImportError as exc:
            raise RuntimeError(
                "Не установлен компонент Excel (openpyxl). Перезапустите программу через обычный ярлык."
            ) from exc

        target = Path(path).expanduser()
        if not target.suffix:
            target = target.with_suffix(".xlsx")
        if target.suffix.lower() != ".xlsx":
            raise ValueError("Для Excel выберите файл с расширением .xlsx")
        target.parent.mkdir(parents=True, exist_ok=True)
        title = self._normalise_excel_sheet_name(sheet_name)

        if target.exists():
            workbook = load_workbook(target)
            worksheet = workbook[title] if title in workbook.sheetnames else workbook.create_sheet(title, 0)
        else:
            workbook = Workbook()
            worksheet = workbook.active
            worksheet.title = title

        records = self.records()
        desired_rows = self._rows(records, {})
        data_columns = len(HEADERS) - 1  # «Комментарий» оставляем владельцу таблицы.
        changed_rows = 0

        current_headers = [
            str(worksheet.cell(row=1, column=column).value or "")
            for column in range(1, len(HEADERS) + 1)
        ]
        header_changed = current_headers != HEADERS
        if header_changed:
            for column, value in enumerate(HEADERS, 1):
                worksheet.cell(row=1, column=column, value=value)

        existing_by_id = {}
        existing_by_phone = {}
        for row_number in range(2, worksheet.max_row + 1):
            account_id = str(worksheet.cell(row=row_number, column=1).value or "").strip()
            phone = str(worksheet.cell(row=row_number, column=3).value or "").strip()
            if account_id:
                existing_by_id[account_id] = row_number
            # Only use phone matching for legacy rows without an ID. A phone
            # number can later be re-used by a different account, and the old
            # historical row must not be overwritten in that case.
            if phone and not account_id:
                existing_by_phone[phone] = row_number

        next_row = max(2, worksheet.max_row + 1)
        touched_rows = []
        for row in desired_rows:
            account_id = str(row[0] or "").strip()
            phone = str(row[2] or "").strip()
            row_number = existing_by_id.get(account_id) or existing_by_phone.get(phone)
            if row_number is None:
                row_number = next_row
                next_row += 1

            existing = [
                worksheet.cell(row=row_number, column=column).value
                for column in range(1, data_columns + 1)
            ]
            desired = row[:data_columns]
            comparable_existing = ["" if value is None else str(value) for value in existing]
            comparable_desired = ["" if value is None else str(value) for value in desired]

            if comparable_existing != comparable_desired:
                for column, value in enumerate(desired, 1):
                    cell = worksheet.cell(row=row_number, column=column, value=value)
                    if isinstance(value, str) and value.startswith("="):
                        # A BIO/name comes from a remote profile.  An Excel
                        # formula here could execute when the file is opened.
                        cell.data_type = "s"
                changed_rows += 1
                touched_rows.append(row_number)

        if header_changed or changed_rows:
            header_fill = PatternFill("solid", fgColor="1F4E78")
            header_font = Font(color="FFFFFF", bold=True)
            for cell in worksheet[1]:
                cell.fill = header_fill
                cell.font = header_font
                cell.alignment = Alignment(horizontal="center", vertical="center", wrap_text=True)
            worksheet.freeze_panes = "A2"
            worksheet.auto_filter.ref = f"A1:{worksheet.cell(row=1, column=len(HEADERS)).coordinate}"
            worksheet.row_dimensions[1].height = 32

            widths = {
                1: 24, 2: 14, 3: 20, 4: 18, 5: 20, 6: 16, 7: 18, 8: 28,
                9: 18, 10: 24, 11: 16, 12: 18, 13: 20, 14: 22, 15: 25, 16: 28,
                17: 18, 18: 14, 19: 20, 20: 20, 21: 20, 22: 20, 23: 16, 24: 14,
                25: 12, 26: 36, 27: 24, 28: 28, 29: 22, 30: 20, 31: 34,
            }
            for index, width in widths.items():
                worksheet.column_dimensions[
                    worksheet.cell(row=1, column=index).column_letter
                ].width = width

            format_rows = touched_rows or list(range(2, worksheet.max_row + 1))
            for row_number in format_rows:
                for column in range(1, len(HEADERS) + 1):
                    worksheet.cell(row=row_number, column=column).alignment = Alignment(
                        vertical="top", wrap_text=True
                    )
                for column in (1, 3, 4, 5, 16, 17):
                    worksheet.cell(row=row_number, column=column).number_format = "@"

            tmp = target.with_name(target.stem + ".tmp.xlsx")
            try:
                workbook.save(tmp)
                os.replace(tmp, target)
            except PermissionError as exc:
                try:
                    if tmp.exists():
                        tmp.unlink()
                except OSError:
                    pass
                raise RuntimeError(
                    "Excel-файл сейчас заблокирован другой программой. Закройте его или разрешите запись; "
                    "изменения будут отправлены при следующей синхронизации."
                ) from exc

        return {
            "target": "excel",
            "rows": len(desired_rows),
            "changed_rows": changed_rows,
            "path": str(target),
        }

    @staticmethod
    def google_service_account_email(credentials_path: str | Path) -> str:
        try:
            raw = json.loads(Path(credentials_path).expanduser().read_text(encoding="utf-8"))
        except Exception:
            return ""
        return str(raw.get("client_email", "") or "").strip()

    def sync_google(
        self,
        credentials_path: str | Path,
        spreadsheet_url_or_id: str,
        *,
        worksheet_name: str = "Аккаунты",
    ) -> dict:
        try:
            import gspread
            from google.oauth2.service_account import Credentials
        except ImportError as exc:
            raise RuntimeError(
                "Не установлены компоненты Google Sheets. Перезапустите программу через обычный ярлык."
            ) from exc

        credentials_path = Path(credentials_path).expanduser()
        if not credentials_path.is_file():
            raise FileNotFoundError("JSON-файл service account не найден")
        sheet_ref = str(spreadsheet_url_or_id or "").strip()
        if not sheet_ref:
            raise ValueError("Не указана ссылка или ID Google-таблицы")
        worksheet_name = str(worksheet_name or "Аккаунты").strip() or "Аккаунты"

        scopes = [
            "https://www.googleapis.com/auth/spreadsheets",
            "https://www.googleapis.com/auth/drive",
        ]
        credentials = Credentials.from_service_account_file(
            str(credentials_path), scopes=scopes
        )
        client = gspread.authorize(credentials)
        if sheet_ref.startswith("http://") or sheet_ref.startswith("https://"):
            spreadsheet = client.open_by_url(sheet_ref)
        else:
            spreadsheet = client.open_by_key(sheet_ref)

        created = False
        try:
            worksheet = spreadsheet.worksheet(worksheet_name)
        except gspread.WorksheetNotFound:
            worksheet = spreadsheet.add_worksheet(
                title=worksheet_name,
                rows=max(200, len(self.records()) + 20),
                cols=len(HEADERS),
            )
            created = True

        existing_values = worksheet.get_all_values()
        records = self.records()
        desired_rows = self._rows(records, {})
        data_columns = len(HEADERS) - 1  # last column is manual Comment.

        if not existing_values:
            matrix = [HEADERS] + desired_rows
            if worksheet.row_count < len(matrix) + 5:
                worksheet.add_rows(len(matrix) + 5 - worksheet.row_count)
            worksheet.update(
                values=matrix,
                range_name="A1",
                value_input_option="RAW",
            )
            changed_rows = len(desired_rows)
        else:
            headers = [str(value or "") for value in existing_values[0]]
            if headers[:len(HEADERS)] != HEADERS:
                worksheet.update(
                    values=[HEADERS],
                    range_name=f"A1:{self._column_letter(len(HEADERS))}1",
                    value_input_option="RAW",
                )

            existing_by_id = {}
            existing_by_phone = {}
            for index, row in enumerate(existing_values[1:], start=2):
                account_id = str(row[0] if len(row) > 0 else "").strip()
                phone = str(row[2] if len(row) > 2 else "").strip()
                if account_id:
                    existing_by_id[account_id] = index
                if phone and not account_id:
                    existing_by_phone[phone] = index

            changed_rows = 0
            next_row = max(2, len(existing_values) + 1)
            updates = []

            for desired in desired_rows:
                account_id = str(desired[0] or "").strip()
                phone = str(desired[2] or "").strip()
                row_number = existing_by_id.get(account_id) or existing_by_phone.get(phone)

                if row_number is None:
                    row_number = next_row
                    next_row += 1
                    existing = []
                else:
                    existing = (
                        existing_values[row_number - 1]
                        if row_number - 1 < len(existing_values)
                        else []
                    )

                existing_data = [
                    str(existing[column] if column < len(existing) else "")
                    for column in range(data_columns)
                ]
                desired_data = [
                    "" if value is None else str(value)
                    for value in desired[:data_columns]
                ]

                if existing_data != desired_data:
                    updates.append((row_number, desired[:data_columns]))
                    changed_rows += 1

            if next_row > worksheet.row_count:
                worksheet.add_rows(next_row - worksheet.row_count + 10)

            # Group adjacent rows so a burst of many account changes becomes a
            # small number of Google API requests instead of one request per row.
            if updates:
                updates.sort(key=lambda item: item[0])
                groups = []
                group_start = updates[0][0]
                group_rows = [updates[0][1]]
                previous_row = updates[0][0]

                for row_number, values in updates[1:]:
                    if row_number == previous_row + 1:
                        group_rows.append(values)
                    else:
                        groups.append((group_start, previous_row, group_rows))
                        group_start = row_number
                        group_rows = [values]
                    previous_row = row_number
                groups.append((group_start, previous_row, group_rows))

                end_col = self._column_letter(data_columns)
                for start_row, end_row, values in groups:
                    worksheet.update(
                        values=values,
                        range_name=f"A{start_row}:{end_col}{end_row}",
                        value_input_option="RAW",
                    )

        try:
            worksheet.freeze(rows=1)
        except Exception:
            pass

        if created or changed_rows:
            try:
                end_col = self._column_letter(len(HEADERS))
                worksheet.format(
                    f"A1:{end_col}1",
                    {
                        "backgroundColor": {"red": 0.12, "green": 0.31, "blue": 0.47},
                        "textFormat": {
                            "foregroundColor": {"red": 1, "green": 1, "blue": 1},
                            "bold": True,
                        },
                        "horizontalAlignment": "CENTER",
                        "wrapStrategy": "WRAP",
                    },
                )
            except Exception:
                pass

        return {
            "target": "google",
            "rows": len(desired_rows),
            "changed_rows": changed_rows,
            "title": spreadsheet.title,
            "worksheet": worksheet.title,
        }

    @staticmethod
    def _column_letter(index: int) -> str:
        result = ""
        number = max(1, int(index))
        while number:
            number, remainder = divmod(number - 1, 26)
            result = chr(65 + remainder) + result
        return result

    def sync_targets(self, settings: dict) -> list[dict]:
        if self.recovery_error:
            raise RuntimeError(self.recovery_error)
        results = []
        if bool(settings.get("excel_enabled")):
            try:
                excel_path = str(settings.get("excel_path", "") or "").strip()
                if not excel_path:
                    raise ValueError("Excel включён, но файл не выбран")
                results.append(
                    self.sync_excel(
                        excel_path,
                        sheet_name=str(settings.get("excel_sheet_name", "Аккаунты") or "Аккаунты"),
                    )
                )
            except Exception as exc:
                results.append({"target": "excel", "error": str(exc)})

        if bool(settings.get("google_enabled")):
            try:
                credentials_path = str(settings.get("google_credentials_path", "") or "").strip()
                google_ref = str(settings.get("google_url", "") or "").strip()
                if not credentials_path or not google_ref:
                    raise ValueError("Google Sheets включён, но не заполнены JSON service account и ссылка на таблицу")
                results.append(
                    self.sync_google(
                        credentials_path,
                        google_ref,
                        worksheet_name=str(settings.get("google_worksheet", "Аккаунты") or "Аккаунты"),
                    )
                )
            except Exception as exc:
                results.append({"target": "google", "error": str(exc)})
        return results
